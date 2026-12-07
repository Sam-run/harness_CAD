"""Semantic checks for MechanicalScene, CADPlan, CADRepair and CADReview.

Port of lib/contracts.js. Each function keeps the JS name in snake_case, the same argument
order, and the same result keys (`errors` plus `scene`, `plan`, `repair`, `review`, `warnings`
or `notes`). A JS `undefined` result is None here. `check_repair` takes its JS options object as
keyword arguments: `failed_step` and `document`.

Each place where the JS code depends on a language quirk has a comment starting with
"JS quirk:". Those quirks are part of the legacy behaviour and are kept on purpose.

One deliberate difference from the JS code: normalize_plan sets the outer diameter expectation of a
machine other than an axial fan rotor from the scene (see OUTER_DIAMETER_NAMES). lib/contracts.js
keeps the value the model wrote.
"""

from __future__ import annotations

import copy
import math
import re
from typing import Any

from app.contracts.jsfmt import (
    MISSING,
    coalesce,
    is_js_integer,
    is_js_number,
    js_round,
    js_str,
    js_truthy,
    nullish,
    object_is,
    prop,
    same_value,
    show_json,
    strict_equal,
)
from app.contracts.schema import (
    CAD_TOOLS,
    PLAN_SCHEMA,
    REPAIR_SCHEMA,
    REVIEW_SCHEMA,
    SCENE_SCHEMA,
    validate,
)

# Global dimensions hang off this virtual component, for example the overall fan diameter.
ASSEMBLY_ID = "assembly"

# Sources that need the user to confirm the value before modelling.
NEEDS_CONFIRMATION = frozenset({"estimated", "unknown"})
# 用户认可的估算值：确认时采用了候选值，没有改数。它仍是估算，只是用户看过了。只由 apply_confirmations 写入。
USER_CONFIRMED = "user_confirmed"

# Tools whose output is a component that can join the assembly.
GEOMETRY_TOOLS = frozenset(
    {"cad_create_primitive", "cad_create_sweep", "cad_create_blade", "cad_create_pattern", "cad_create_linear_pattern"}
)

# Validation expectations compared by diff_plans, as (field, label).
VALIDATION_FIELDS = [
    ("expect_solids", "实体数期望"),
    ("expect_bbox_diameter_mm", "外径期望（mm）"),
    ("expect_length_mm", "总长期望（mm）"),
    ("bbox_tolerance_ratio", "容差比例"),
]

# 非风扇机型的外径期望取自 assembly 上的这些尺寸，按优先级排列。
OUTER_DIAMETER_NAMES = (
    "overall_diameter",
    "max_outer_diameter",
    "maximum_outer_diameter",
    "max_casing_diameter",
    "outer_diameter",
)

# Repair arguments the model may change on its own. Any other change needs user confirmation.
# The assembly mode is not one of them: it decides the final solid count, so the expectation has to change with it.
TUNABLE_ARGUMENTS = frozenset({"sections", "overlap_into_hub", "thickness_ratio", "root_chord", "tip_chord"})
# Blade attributes cad_modify_component may change on its own (the blade's internal parameters).
TUNABLE_PROPERTIES = frozenset({"Sections", "OverlapIntoHub", "ThicknessRatio", "RootChord", "TipChord"})
MAX_REPAIR_ACTIONS = 5
# A move larger than this changes the layout, so it needs user confirmation. Unit: mm.
MAX_AUTO_MOVE_MM = 2000


# ---------------------------------------------------------------- helpers


def _args(step: Any) -> dict[str, Any]:
    """`step.arguments ?? {}`. Reads only. Writes go to step["arguments"] directly."""
    args = prop(step, "arguments")
    return args if isinstance(args, dict) else {}


def _depends(step: dict[str, Any]) -> list[str]:
    """`step.depends_on ?? []`."""
    return list(coalesce(prop(step, "depends_on"), []))


def _find_index(steps: list[dict[str, Any]], tool: str) -> int:
    """Array.findIndex: the first index with this tool, or -1."""
    for i, step in enumerate(steps):
        if step["tool"] == tool:
            return i
    return -1


def _dimension(scene: dict[str, Any], component_id: str, name: str) -> dict[str, Any] | None:
    """`scene.dimensions.find(d => d.component_id === componentId && d.name === name)`."""
    for d in scene["dimensions"]:
        if d.get("component_id") == component_id and d.get("name") == name:
            return d
    return None


def _range_error(dim: dict[str, Any]) -> str | None:
    label = f"{dim['component_id']}.{dim['name']}"
    value = dim["value"]
    if dim["source"] == "unknown":
        # An unknown value is not used for modelling, so its range is not checked.
        return None
    if dim["unit"] == "mm" and not (value > 0 and value <= 100_000):
        return f"{label} = {js_str(value)} mm 不合理，应大于 0 且不超过 100000"
    if dim["unit"] == "deg" and not (abs(value) <= 360):
        return f"{label} = {js_str(value)}° 超出 ±360°"
    if dim["unit"] == "count" and not (is_js_integer(value) and 1 <= value <= 1000):
        return f"{label} = {js_str(value)} 不是 1 到 1000 的整数"
    return None


def _numbers_in(text: Any) -> list[float]:
    # JS: [...String(text ?? '').matchAll(/\d+(?:\.\d+)?/g)]. \d is ASCII in JS, so re.ASCII here.
    source = "" if nullish(text) else js_str(text)
    return [float(m) for m in re.findall(r"\d+(?:\.\d+)?", source, re.ASCII)]


def _sanity_errors(scene: dict[str, Any]) -> list[str]:
    """Machine-specific checks. Only the axial fan rotor has rules for now."""
    errors: list[str] = []
    if scene.get("machine_type") != "axial_fan_rotor":
        return errors
    fan = _dimension(scene, ASSEMBLY_ID, "fan_diameter")
    hub = _dimension(scene, "Hub", "diameter")
    if (
        fan is not None
        and hub is not None
        and fan["source"] != "unknown"
        and hub["source"] != "unknown"
        and not (hub["value"] < fan["value"])
    ):
        errors.append(f"轮毂直径 {js_str(hub['value'])} mm 必须小于风扇直径 {js_str(fan['value'])} mm")
    twist = _dimension(scene, "Blade", "twist_angle")
    if twist is not None and twist["source"] != "unknown" and abs(twist["value"]) > 90:
        errors.append(f"叶片扭转角 {js_str(twist['value'])}° 超出 ±90°")
    return errors


# ---------------------------------------------------------------- scene


# unknown 的尺寸超过这个比例时，认为模型在偷懒，要求重估。只在总数不少于 MIN_DIMS_FOR_UNKNOWN_RATIO 时检查，
# 尺寸很少的需求（例如只有三四项）全是 unknown 也可能是真的没有线索。
MAX_UNKNOWN_RATIO = 0.5
MIN_DIMS_FOR_UNKNOWN_RATIO = 6


def unknown_ratio_error(scene: dict[str, Any]) -> str | None:
    """unknown 的尺寸占比过高时返回给模型的修正说明，否则返回 None。

    unknown 的值不参与建模，用户只能逐项手填。尽量让模型先给估算值，用户核对比从零填写省事得多。
    """
    dims = scene["dimensions"]
    if len(dims) < MIN_DIMS_FOR_UNKNOWN_RATIO:
        return None
    unknown = [d for d in dims if d["source"] == "unknown"]
    if len(unknown) / len(dims) <= MAX_UNKNOWN_RATIO:
        return None
    names = "、".join(f"{d['component_id']}.{d['name']}" for d in unknown[:8])
    more = f" 等 {len(unknown)} 项" if len(unknown) > 8 else ""
    return (
        f"{len(unknown)}/{len(dims)} 项尺寸标成了 unknown（{names}{more}），太多了。"
        "请对这些尺寸给出同类产品常见规格的正数估算值，source 改为 estimated，confidence 可低到 0.2。"
        "先估整体包络，再按比例推各部件。只有完全没有线索的尺寸才保留 unknown。"
    )


def check_scene(
    raw: Any,
    request: str = "",
    trusted: list[Any] | tuple[Any, ...] = (),
    *,
    allow_many_unknown: bool = True,
) -> dict[str, Any]:
    """Check a MechanicalScene.

    A `user_input` dimension must match a number in the user's request. A number that is not in
    the request is downgraded to `estimated` and reported in `warnings`. `trusted` holds values
    the user confirmed later in the conversation. They count as typed numbers.

    allow_many_unknown 为 False 时，unknown 占比超过 MAX_UNKNOWN_RATIO 算校验错误，让模型重估。
    调用方在最后一次尝试时传 True 放行：不要因为模型始终给不出估算值就让整个分析失败。

    Returns {"errors", "scene", "warnings"}. `scene` is None when there are errors.
    """
    errors = validate(SCENE_SCHEMA, raw)
    if errors:
        return {"errors": errors, "scene": None, "warnings": []}

    scene = copy.deepcopy(raw)
    warnings: list[str] = []
    ids: set[str] = set()
    for component in scene["components"]:
        if component["id"] in ids:
            errors.append(f"组件 id 重复：{component['id']}")
        ids.add(component["id"])
    if ASSEMBLY_ID in ids:
        errors.append(f"组件 id 不能使用保留字 {ASSEMBLY_ID}")

    seen: set[str] = set()
    typed = _numbers_in(request) + [n for n in trusted if is_js_number(n)]
    for dim in scene["dimensions"]:
        if dim["component_id"] != ASSEMBLY_ID and dim["component_id"] not in ids:
            errors.append(f"尺寸 {dim['name']} 引用了不存在的组件 {dim['component_id']}")
        key = f"{dim['component_id']}.{dim['name']}"
        if key in seen:
            errors.append(f"尺寸重复：{key}")
        seen.add(key)
        problem = _range_error(dim)
        if problem:
            errors.append(problem)
        # user_confirmed 只能由确认环节写入。模型自己标的不可信，按估算处理，让用户确认。
        if dim["source"] == USER_CONFIRMED:
            dim["source"] = "estimated"
            dim["confidence"] = min(dim["confidence"], 0.5)
            warnings.append(f"{key} 标记为用户认可的估算值，但用户还没有确认过，已改为估算，需要确认")
        # JS quirk: a value counts as typed when it is within 1e-9 of any typed number, so 24.0000000001 matches 24.
        if dim["source"] == "user_input" and not any(abs(n - dim["value"]) < 1e-9 for n in typed):
            dim["source"] = "estimated"
            dim["confidence"] = min(dim["confidence"], 0.5)
            warnings.append(
                f"{key} = {js_str(dim['value'])} 标记为用户输入，但在用户原话里找不到这个数字，已降级为估算，需要确认"
            )
    for relation in scene["relations"]:
        for end in (relation["from"], relation["to"]):
            if end not in ids:
                errors.append(f"关系 {relation['type']} 引用了不存在的组件 {end}")
    errors.extend(_sanity_errors(scene))
    if not errors and not allow_many_unknown:
        problem = unknown_ratio_error(scene)
        if problem:
            errors.append(problem)
    return {"errors": errors, "scene": None if errors else scene, "warnings": warnings}


def pending_confirmations(scene: dict[str, Any]) -> list[dict[str, Any]]:
    """Dimensions whose source is `estimated` or `unknown`. An unknown value is reported as None (null in JSON)."""
    return [
        {
            "component_id": d["component_id"],
            "name": d["name"],
            "unit": d["unit"],
            "value": None if d["source"] == "unknown" else d["value"],
            "source": d["source"],
        }
        for d in scene["dimensions"]
        if d["source"] in NEEDS_CONFIRMATION
    ]


# ---------------------------------------------------------------- re-estimate

# 整体包络：用户给的总长、总宽、总高（mm）。与建模坐标一致：长沿 X、宽沿 Y、高沿 Z。
# 刻意不用 overall_length：它在 normalize_plan 里是沿 Z 轴的总长校验期望，这里的包络只用来约束估算，不产生校验期望。
ENVELOPE_NAMES = {"length": "envelope_length", "width": "envelope_width", "height": "envelope_height"}
ENVELOPE_AXES = {"length": ("总长", "X"), "width": ("总宽", "Y"), "height": ("总高", "Z")}
# 给全三个包络尺寸时，部件的单项长度不能超过最大包络尺寸的这个倍数（留 5% 余量给估算误差）。
ENVELOPE_SLACK = 1.05
_ENVELOPE_NOTE = "整体包络由用户给定："


def check_estimates(
    raw: Any,
    targets: list[dict[str, Any]],
    envelope: dict[str, float] | None = None,
    *,
    lenient: bool = False,
) -> dict[str, Any]:
    """校验模型对“待估算列表”给出的估算。

    raw 形如 {"estimates": [{"component_id", "name", "value", "confidence"}], "notes": [...]}。
    估算必须引用待估算列表里的项，不能重复，数值要通过单位对应的范围检查。
    lenient 为 False 时还要求覆盖全部待估算项，且（给全三个包络尺寸时）部件的 mm 尺寸不超过最大包络尺寸；
    这两条是软性要求，调用方在最后一次尝试传 True 放行，缺的项保持原样。

    返回 {"errors", "result"}。result 是 {"estimates": [...], "notes": [...]}，有错误时为 None。
    """
    errors: list[str] = []
    if not isinstance(raw, dict) or not isinstance(raw.get("estimates"), list):
        return {"errors": ["输出必须是对象，且含 estimates 数组"], "result": None}

    wanted = {(t["component_id"], t["name"]): t for t in targets}
    seen: dict[tuple[str, str], dict[str, Any]] = {}
    for index, item in enumerate(raw["estimates"]):
        if not isinstance(item, dict):
            errors.append(f"estimates[{index}] 必须是对象")
            continue
        component_id, name = item.get("component_id"), item.get("name")
        key = (component_id, name)
        label = f"{js_str(component_id)}.{js_str(name)}"
        target = wanted.get(key) if isinstance(component_id, str) and isinstance(name, str) else None
        if target is None:
            errors.append(f"{label} 不在待估算列表里，只能估算列表中的尺寸，不能新增")
            continue
        if key in seen:
            errors.append(f"{label} 重复")
            continue
        value, confidence = item.get("value"), item.get("confidence")
        if not is_js_number(value) or not math.isfinite(value):
            errors.append(f"{label} 的 value 必须是数字")
            continue
        problem = _range_error(
            {"component_id": component_id, "name": name, "value": value, "unit": target["unit"], "source": "estimated"}
        )
        if problem:
            errors.append(problem)
            continue
        if not is_js_number(confidence) or not 0 <= confidence <= 1:
            errors.append(f"{label} 的 confidence 必须是 0 到 1 的数")
            continue
        rounded = value if target["unit"] == "count" else round(value, 1)
        seen[key] = {"component_id": component_id, "name": name, "value": rounded, "confidence": confidence}

    if not lenient and not errors:
        missing = [f"{t['component_id']}.{t['name']}" for t in targets if (t["component_id"], t["name"]) not in seen]
        if missing:
            shown = "、".join(missing[:10]) + (f" 等 {len(missing)} 项" if len(missing) > 10 else "")
            errors.append(f"还有 {len(missing)} 项没有估算：{shown}。每个待估算项都要给出估算值")
        if envelope and set(envelope) == set(ENVELOPE_NAMES):
            limit = max(envelope.values()) * ENVELOPE_SLACK
            too_big = [
                f"{key[0]}.{key[1]} = {js_str(est['value'])} mm"
                for key, est in seen.items()
                if wanted[key]["unit"] == "mm" and key[0] != ASSEMBLY_ID and est["value"] > limit
            ]
            if too_big:
                errors.append(
                    f"这些尺寸超过了整体包络的最大边 {js_str(max(envelope.values()))} mm，部件放不进去：{'、'.join(too_big[:8])}。"
                    "请按包络的比例重新估算"
                )

    notes = [n for n in coalesce(raw.get("notes"), []) if isinstance(n, str) and n.strip()][:3]
    if errors:
        return {"errors": errors, "result": None}
    return {"errors": [], "result": {"estimates": list(seen.values()), "notes": notes}}


def apply_estimates(
    scene: dict[str, Any],
    estimates: list[dict[str, Any]],
    envelope: dict[str, float] | None = None,
    notes: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """把估算写回 Scene，返回 {"scene", "applied"}。原对象不改。

    只改仍待确认（estimated 或 unknown）的尺寸。已经被用户确认或图上有标注的尺寸不会被覆盖：
    估算期间用户可能又确认了一些值，合并时以当时的 Scene 为准。
    包络尺寸作为 assembly 上的 user_input（置信度 1）写入，不存在时新增；说明写进 assumptions。
    """
    nxt = copy.deepcopy(scene)
    applied = 0
    for est in estimates:
        dim = _dimension(nxt, est["component_id"], est["name"])
        if dim is None or dim["source"] not in NEEDS_CONFIRMATION:
            continue
        dim["value"] = est["value"]
        dim["source"] = "estimated"
        dim["confidence"] = est["confidence"]
        applied += 1

    for axis, value in (envelope or {}).items():
        name = ENVELOPE_NAMES[axis]
        dim = _dimension(nxt, ASSEMBLY_ID, name)
        if dim is None:
            dim = {"component_id": ASSEMBLY_ID, "name": name, "unit": "mm"}
            nxt["dimensions"].append(dim)
        dim.update(value=value, source="user_input", confidence=1)
    assumptions: list[str] = nxt.setdefault("assumptions", [])
    if envelope:
        # 重复重估时只保留最新一条包络说明，不堆积。
        assumptions[:] = [a for a in assumptions if not a.startswith(_ENVELOPE_NOTE)]
        merged = scene_envelope(nxt)
        parts = [f"{ENVELOPE_AXES[a][0]}（沿 {ENVELOPE_AXES[a][1]}）{js_str(merged[a])} mm" for a in ENVELOPE_NAMES if a in merged]
        assumptions.append(f"{_ENVELOPE_NOTE}{'，'.join(parts)}。各部件的估算值按它推算")
    assumptions.extend(n for n in notes if n not in assumptions)
    return {"scene": nxt, "applied": applied}


def scene_envelope(scene: dict[str, Any]) -> dict[str, float]:
    """Scene 里已经确定的整体包络 {length, width, height}，没有的轴不出现。"""
    found: dict[str, float] = {}
    for axis, name in ENVELOPE_NAMES.items():
        dim = _dimension(scene, ASSEMBLY_ID, name)
        if dim is not None and dim["unit"] == "mm" and dim["source"] not in NEEDS_CONFIRMATION and dim["value"] > 0:
            found[axis] = dim["value"]
    return found


def apply_confirmations(scene: dict[str, Any], confirmations: list[Any] | tuple[Any, ...] = ()) -> dict[str, Any]:
    """Write user-confirmed values back to the scene.

    来源按用户做了什么来写，不一律写成 user_input：
    - 原来是 estimated，提交值等于候选值（用户采用了估算值）：user_confirmed，置信度保持原值；
    - 提交值与原值不同（用户改了数），或原来是 unknown：user_input，置信度 1；
    - 原来已是确定来源（user_input、image_label、user_confirmed）且值没变：保持原样。
    这里与 lib/contracts.js 的 applyConfirmations 不同，插件路径仍一律写 user_input。

    A confirmation for a dimension that is not in the scene is an error, so the user cannot add
    dimensions the model did not list. Returns {"errors", "scene"}.
    """
    nxt = copy.deepcopy(scene)
    errors: list[str] = []
    for c in confirmations:
        # JS quirk: `c?.component_id` is undefined for a non-object, and the message prints the word "undefined".
        component_id = prop(c, "component_id")
        name = prop(c, "name")
        value = prop(c, "value")
        key = f"{js_str(component_id)}.{js_str(name)}"
        if (
            not isinstance(component_id, str)
            or not isinstance(name, str)
            or not is_js_number(value)
            or not math.isfinite(value)
        ):
            errors.append(f"确认项 {key} 格式不对，需要 component_id、name 和数值 value")
            continue
        existing = _dimension(nxt, component_id, name)
        if existing is None:
            errors.append(f"确认项 {key} 不在尺寸清单里。需要新增尺寸时请先重新分析，或在需求里写明")
            continue
        unchanged = existing["source"] != "unknown" and abs(existing["value"] - value) < 1e-9
        if not unchanged:
            existing["source"] = "user_input"
            existing["confidence"] = 1
        elif existing["source"] == "estimated":
            existing["source"] = USER_CONFIRMED
        existing["value"] = value
        problem = _range_error(existing)
        if problem:
            errors.append(problem)
    errors.extend(_sanity_errors(nxt))
    return {"errors": errors, "scene": None if errors else nxt}


# ---------------------------------------------------------------- plan


def _confirmed_outer_diameter(scene: dict[str, Any]) -> dict[str, Any] | None:
    """Scene 里用户已确认的整机外径（assembly 上、单位 mm、来源不是估算或未知）。没有返回 None。"""
    dimensions = coalesce(scene.get("dimensions"), [])
    for name in OUTER_DIAMETER_NAMES:
        for dim in dimensions:
            if (
                dim["component_id"] == ASSEMBLY_ID
                and dim["name"] == name
                and dim["unit"] == "mm"
                and dim["source"] not in NEEDS_CONFIRMATION
            ):
                return dim
    return None


def check_plan(raw: Any) -> dict[str, Any]:
    """Check a CADPlan: schema, step references, dependency order, and the first and last steps.

    Each step's arguments are checked against its tool contract in cad-tools.json. Those errors
    carry the step id in their path, for example `s2.arguments.primitive_type`.
    Returns {"errors", "plan"}. `plan` is None when there are errors.
    """
    errors = validate(PLAN_SCHEMA, raw)
    if errors:
        return {"errors": errors, "plan": None}
    plan = copy.deepcopy(raw)
    done: set[str] = set()
    for index, step in enumerate(plan["steps"]):
        step_id = step["step_id"]
        if step_id in done:
            errors.append(f"步骤 id 重复：{step_id}")
        for dep in _depends(step):
            if dep not in done:
                errors.append(f"步骤 {step_id} 依赖 {dep}，但它不在前面的步骤里")
        done.add(step_id)
        contract = CAD_TOOLS.get(step["tool"])
        if contract is not None:
            errors.extend(validate(contract["arguments"], step["arguments"], f"{step_id}.arguments"))
        if index == 0 and step["tool"] != "cad_create_document":
            errors.append("第一步必须是 cad_create_document")
        if index > 0 and step["tool"] == "cad_create_document":
            errors.append(f"步骤 {step_id}：cad_create_document 只能出现一次，且必须是第一步")

    tools = [s["tool"] for s in plan["steps"]]
    if "cad_validate" not in tools:
        errors.append("计划必须包含 cad_validate 步骤")
    if plan["exports"] and "cad_export" not in tools:
        errors.append("计划声明了导出格式，但没有 cad_export 步骤")
    last_validate = max((i for i, t in enumerate(tools) if t == "cad_validate"), default=-1)
    # JS quirk: with no cad_export, the JS code uses Infinity as the export index, so the order check never fails.
    first_export = tools.index("cad_export") if "cad_export" in tools else math.inf
    if last_validate > first_export:
        errors.append("cad_validate 必须在 cad_export 之前")
    return {"errors": errors, "plan": None if errors else plan}


# ---------------------------------------------------------------- normalization


def component_names_by_id(plan: dict[str, Any]) -> dict[str, list[str]]:
    """Map each scene component id to its FreeCAD component names.

    Only names listed in a cad_assemble step count. A pattern's source component is left out,
    because the pattern replaces it in the assembly.
    """
    # Lists instead of sets: a JS Set accepts any value, but a Python set rejects unhashable ones.
    assembled: list[Any] = []
    for step in plan["steps"]:
        if step["tool"] == "cad_assemble":
            assembled.extend(coalesce(prop(_args(step), "components"), []))
    pattern_sources: list[Any] = [
        prop(_args(step), "source_component")
        for step in plan["steps"]
        if step["tool"] in ("cad_create_pattern", "cad_create_linear_pattern")
    ]

    by_id: dict[str, list[str]] = {}
    for step in plan["steps"]:
        component_id = prop(step, "component_id")
        if step["tool"] not in GEOMETRY_TOOLS or not isinstance(component_id, str):
            continue
        args = _args(step)
        # JS quirk: a pattern without component_name gets "<source>_Pattern". A missing source gives "undefined_Pattern".
        default_name = (
            f"{js_str(prop(args, 'source_component'))}_Pattern" if step["tool"] == "cad_create_pattern" else MISSING
        )
        name = coalesce(prop(args, "component_name"), default_name)
        if not isinstance(name, str) or name not in assembled or name in pattern_sources:
            continue
        by_id.setdefault(component_id, []).append(name)
    return by_id


def _solids_table(steps: list[dict[str, Any]]) -> tuple[dict[Any, Any], Any, dict[Any, Any]] | None:
    """Count the solids of every component the steps create, one by one.

    A primitive, a sweep or a blade is 1. A pattern is count times its source. A compound assembly is the sum of its parts.
    A fuse assembly depends on whether the shapes touch, so its count is None. A cad_modify_component step can change
    the geometry, so nothing after it can be counted and the whole table is None.
    Returns (solids by component name, the last component created, {assembly name: (component names, their counts)}).
    """
    solids: dict[Any, Any] = {}
    assembles: dict[Any, Any] = {}
    final: Any = MISSING
    for step in steps:
        args = _args(step)
        tool = step["tool"]
        if tool == "cad_modify_component":
            return None
        if tool in ("cad_create_primitive", "cad_create_sweep", "cad_create_blade"):
            name = prop(args, "component_name")
            solids[name] = 1
            final = name
        elif tool in ("cad_create_pattern", "cad_create_linear_pattern"):
            suffix = "_Pattern" if tool == "cad_create_pattern" else "_LinearPattern"
            # JS quirk: the template uses the source_component text, so a missing source gives "undefined_Pattern".
            name = coalesce(prop(args, "component_name"), f"{js_str(prop(args, 'source_component'))}{suffix}")
            source = solids.get(prop(args, "source_component"))
            count = prop(args, "count")
            solids[name] = source * count if is_js_integer(source) and is_js_integer(count) else None
            final = name
        elif tool == "cad_assemble":
            components = coalesce(prop(args, "components"), [])
            parts = [solids.get(n) for n in components]
            mode = coalesce(prop(args, "mode"), "fuse")
            # compound adds the parts up. fuse depends on the geometry, so its count is unknown.
            total = sum(parts) if mode == "compound" and all(is_js_integer(p) for p in parts) else None
            assembly_name = prop(args, "assembly_name")
            solids[assembly_name] = total
            assembles[assembly_name] = (components, parts)
            final = assembly_name
    return solids, final, assembles


def expected_solids(steps: list[dict[str, Any]], target: Any = None) -> int | None:
    """Work out the solid count the validation target should have, from the steps before it.

    Returns None when the count cannot be known. That happens when a cad_modify_component step
    appears, because it can change the geometry. Fuse results are also not counted, because they
    depend on whether the shapes intersect. `target` is the component to check. When it is absent,
    the last component created is used, as in FreeCAD.
    """
    table = _solids_table(steps)
    if table is None:
        return None
    solids, final, _ = table
    count = solids.get(coalesce(target, final))
    return int(count) if is_js_integer(count) and count >= 1 else None


def expected_part_solids(steps: list[dict[str, Any]], target: Any = None) -> dict[str, int] | None:
    """When the validation target is an assembly, the solid count each of its parts should have (part name -> count).

    On a failed solid-count check the node uses it to say which part has too many or too few. It only holds the parts
    that can be counted. Returns None when the target is not an assembly, or no part can be counted.
    A fuse assembly's total cannot be counted, but each part's own count before the fuse is certain, so fuse has a result too.
    """
    table = _solids_table(steps)
    if table is None:
        return None
    _, final, assembles = table
    assembly = assembles.get(coalesce(target, final))
    if assembly is None:
        return None
    components, parts = assembly
    out = {name: int(n) for name, n in zip(components, parts, strict=True) if is_js_integer(n) and n >= 1}
    return out or None


def normalize_plan(plan: dict[str, Any], scene: dict[str, Any] | None = None) -> dict[str, Any]:
    """Add the checks the model tends to forget, from the scene and from the plan's own rules.

    Returns {"plan", "notes"}. `notes` lists each change in plain text for people to read.
      1. Overall length from the scene's assembly.overall_length.
      2. Outer diameter of a machine other than an axial fan rotor: taken from the confirmed
         assembly dimension (OUTER_DIAMETER_NAMES). The value the model wrote is replaced, and
         removed when the scene has no confirmed one. Only applies when a scene is given.
      3. The `contains` relation becomes an expect_within check.
      4. Expectations at plan level are copied onto the validation step, so it carries them.
      5. Preview moves before validation, and validation depends on it. A preview is added when
         none exists.
      6. Expected solid count is derived from the steps (see expected_solids).
      7. GLB is appended to the exports. GLB is for the viewer, not a deliverable.
    """
    nxt = copy.deepcopy(plan)
    notes: list[str] = []
    by_id = component_names_by_id(nxt)
    steps = nxt["steps"]
    validate_idx = _find_index(steps, "cad_validate")
    # JS quirk: `steps[-1]` is undefined in JS when there is no validate step. Python would return the
    # last step, so the lookup is guarded here.
    validate_step = steps[validate_idx] if validate_idx >= 0 else None
    validation = nxt["validation"]

    overall = None
    if scene is not None:
        overall = next(
            (
                d
                for d in coalesce(scene.get("dimensions"), [])
                if d["component_id"] == ASSEMBLY_ID
                and d["name"] == "overall_length"
                and d["unit"] == "mm"
                and d["source"] != "unknown"
            ),
            None,
        )
    if overall is not None and validate_step is not None and prop(validation, "expect_length_mm") is MISSING:
        validation["expect_length_mm"] = overall["value"]
        validate_step["arguments"]["expect_length_mm"] = overall["value"]
        notes.append(f"补充总长校验：{js_str(overall['value'])} mm")

    # 非风扇机型的外径期望不采用规划模型自己写的值：它是模型按自己的步骤推算的，等于自己核对自己。
    if scene is not None and scene.get("machine_type") != "axial_fan_rotor":
        field = "expect_bbox_diameter_mm"
        diameter = _confirmed_outer_diameter(scene)
        expected = None if diameter is None else diameter["value"]
        targets = [validation] if validate_step is None else [validate_step["arguments"], validation]
        written = next((target[field] for target in targets if field in target), None)
        for target in targets:
            if expected is None:
                target.pop(field, None)
            else:
                target[field] = expected
        if expected is None and written is not None:
            notes.append(f"去掉外径期望 {js_str(written)} mm：Scene 里没有已确认的整机外径，不按规划自行推算的值校验")
        elif expected is not None and not strict_equal(written, expected):
            notes.append(
                f"外径期望：{js_str(coalesce(written, '未写'))} -> {js_str(expected)} mm（取已确认的 assembly.{diameter['name']}）"
            )

    # Each container collects the component ids it contains.
    containers: dict[str, list[str]] = {}
    if scene is not None:
        for relation in coalesce(scene.get("relations"), []):
            if relation["type"] != "contains":
                continue
            containers.setdefault(relation["from"], []).append(relation["to"])
    if validate_step is not None and not js_truthy(prop(validation, "expect_within")):
        for container_id, inside in containers.items():
            container = by_id.get(container_id)
            components = list(dict.fromkeys(name for inner_id in inside for name in by_id.get(inner_id, [])))
            if not container or not components:
                continue
            spec = {"container": container, "components": components}
            # The same object is stored in both places, as in the JS code. Nothing below mutates it.
            validation["expect_within"] = spec
            validate_step["arguments"]["expect_within"] = spec
            notes.append(f"补充包含检查：{len(components)} 个部件必须在 {'、'.join(container)} 范围内")
            break  # Only one container is supported for now (the casing).

    if validate_step is not None:
        derived = expected_solids(steps[:validate_idx], prop(validate_step["arguments"], "component_name"))
        if derived is not None:
            written = coalesce(prop(validate_step["arguments"], "expect_solids"), prop(validation, "expect_solids"))
            if not strict_equal(written, derived):
                notes.append(
                    f"校正实体数期望：{js_str(coalesce(written, '未写'))} -> {js_str(derived)}（按计划的阵列展开后推算）"
                )
            validation["expect_solids"] = derived
            validate_step["arguments"]["expect_solids"] = derived
        # 部件明细只用来在实体数不符时说明是哪个部件多了或少了，不参与通过与否。推算得出才写，推算不出来就去掉，不信模型自己写的
        part_solids = expected_part_solids(steps[:validate_idx], prop(validate_step["arguments"], "component_name"))
        if part_solids:
            validate_step["arguments"]["expect_part_solids"] = part_solids
        else:
            validate_step["arguments"].pop("expect_part_solids", None)
        # Copy plan-level expectations onto the validation step, unless the step sets them itself.
        for field in ("expect_solids", "expect_bbox_diameter_mm", "bbox_tolerance_ratio"):
            if prop(validation, field) is not MISSING and prop(validate_step["arguments"], field) is MISSING:
                validate_step["arguments"][field] = validation[field]

    # Move the preview before validation, so validation can depend on it.
    render_idx = _find_index(steps, "cad_render_preview")
    if render_idx > validate_idx >= 0:
        render = steps.pop(render_idx)
        before = steps[validate_idx - 1] if validate_idx >= 1 else None
        render["depends_on"] = [before["step_id"]] if before is not None else []
        steps.insert(validate_idx, render)
        moved = next(s for s in steps if s["tool"] == "cad_validate")
        moved["depends_on"] = list(
            dict.fromkeys([d for d in _depends(moved) if d != render["step_id"]] + [render["step_id"]])
        )
        notes.append("预览调整到校验之前")

    # Without a preview step, add one for the self-review gate. It renders the assembly.
    if not any(s["tool"] == "cad_render_preview" for s in steps) and validate_idx >= 0:
        document = prop(steps[0]["arguments"], "document")
        step_id = "render_preview"
        while any(s["step_id"] == step_id for s in steps):
            step_id += "_"
        before = steps[validate_idx - 1] if validate_idx >= 1 else None
        arguments: dict[str, Any] = {}
        # JS quirk: JS writes `document: undefined` here, and JSON drops it. Python leaves the key out.
        if document is not MISSING:
            arguments["document"] = document
        arguments["views"] = ["iso", "front", "side", "top"]
        steps.insert(
            validate_idx,
            {
                "step_id": step_id,
                "tool": "cad_render_preview",
                "arguments": arguments,
                "depends_on": [before["step_id"]] if before is not None else [],
                "note": "预览自评需要的图（代码补充）",
            },
        )
        moved = next(s for s in steps if s["tool"] == "cad_validate")
        moved["depends_on"] = list(dict.fromkeys(_depends(moved) + [step_id]))
        notes.append("补充预览步骤")

    # GLB is for the viewer, not a deliverable, so it is always added.
    export_step = next((s for s in steps if s["tool"] == "cad_export"), None)
    if export_step is not None and "GLB" not in export_step["arguments"]["formats"]:
        export_step["arguments"]["formats"] = [*export_step["arguments"]["formats"], "GLB"]
        notes.append("追加 GLB（右侧按部件查看用）")
    if "GLB" not in nxt["exports"]:
        nxt["exports"] = [*nxt["exports"], "GLB"]
    return {"plan": nxt, "notes": notes}


# ---------------------------------------------------------------- replanning


def _produced_name(step: dict[str, Any]) -> str | None:
    """The FreeCAD component name a step produces. A pattern without component_name uses the default name."""
    args = _args(step)
    if isinstance(prop(args, "component_name"), str):
        return args["component_name"]
    if step["tool"] == "cad_create_pattern":
        return f"{js_str(prop(args, 'source_component'))}_Pattern"
    if step["tool"] == "cad_create_linear_pattern":
        return f"{js_str(prop(args, 'source_component'))}_LinearPattern"
    return None


def plan_facts(plan: dict[str, Any]) -> dict[str, Any]:
    """Facts in a plan that decide the final model and how it is accepted.

    Returns {"key_of", "parts", "validation"}:
      key_of: maps a FreeCAD component name to its scene component id. A name with no id maps to
              itself. A component renamed between plans therefore does not count as removed.
      parts: the direct parts of the last cad_assemble step.
      validation: the plan-level validation merged with the validate step's arguments. The step's
                  arguments win, because they are what runs.
    """
    id_by_name: dict[str, str] = {}
    for step in plan["steps"]:
        name = _produced_name(step)
        if not isinstance(name, str):
            continue
        # A pattern without component_id takes its source's id, so renaming the pattern is not a change.
        component_id = coalesce(prop(step, "component_id"), id_by_name.get(prop(_args(step), "source_component")))
        if isinstance(component_id, str):
            id_by_name[name] = component_id
    assemble = next((s for s in reversed(plan["steps"]) if s["tool"] == "cad_assemble"), None)
    validate_step = next((s for s in plan["steps"] if s["tool"] == "cad_validate"), None)
    validate_args = _args(validate_step) if validate_step is not None else {}
    return {
        "key_of": lambda name: id_by_name.get(name, name),
        "parts": coalesce(prop(_args(assemble), "components"), []) if assemble is not None else [],
        "validation": {**coalesce(plan.get("validation"), {}), **validate_args},
    }


def _change(diff: dict[str, list[Any]]) -> str:
    parts = []
    if diff["removed"]:
        parts.append(f"减少 {'、'.join(js_str(x) for x in diff['removed'])}")
    if diff["added"]:
        parts.append(f"增加 {'、'.join(js_str(x) for x in diff['added'])}")
    return "；".join(parts)


def diff_plans(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """Differences between two plans, one line of text each. Returns [] when nothing changed.

    Replanning can quietly change the parts and the acceptance rules. The operator needs to see
    those changes to judge whether the model still meets the request.
    """
    a = plan_facts(before)
    b = plan_facts(after)

    def compare(list_a: list[Any], list_b: list[Any]) -> dict[str, list[Any]]:
        return {
            "removed": [n for n in list_a if not any(strict_equal(b["key_of"](m), a["key_of"](n)) for m in list_b)],
            "added": [m for m in list_b if not any(strict_equal(a["key_of"](n), b["key_of"](m)) for n in list_a)],
        }

    lines: list[str] = []
    parts = compare(a["parts"], b["parts"])
    if parts["removed"] or parts["added"]:
        lines.append(f"装配部件 {len(a['parts'])} -> {len(b['parts'])} 个：{_change(parts)}")

    for field, label in VALIDATION_FIELDS:
        va = prop(a["validation"], field)
        vb = prop(b["validation"], field)
        if not object_is(va, vb):
            lines.append(f"{label}：{js_str(coalesce(va, '未设'))} -> {js_str(coalesce(vb, '未设'))}")

    within_a = prop(a["validation"], "expect_within")
    within_b = prop(b["validation"], "expect_within")
    if js_truthy(within_a) and not js_truthy(within_b):
        lines.append("包含检查：新计划取消了")
    elif not js_truthy(within_a) and js_truthy(within_b):
        lines.append("包含检查：新计划新增")
    elif js_truthy(within_a) and js_truthy(within_b):
        container = compare(within_a["container"], within_b["container"])
        if container["removed"] or container["added"]:
            lines.append(
                f"包含检查的容器：{'、'.join(within_a['container'])} -> {'、'.join(within_b['container'])}"
            )
        inside = compare(within_a["components"], within_b["components"])
        if inside["removed"] or inside["added"]:
            lines.append(
                f"包含检查的部件 {len(within_a['components'])} -> {len(within_b['components'])} 个：{_change(inside)}"
            )
    return lines


# ---------------------------------------------------------------- repair and review


def _guarded_changes(original: dict[str, Any], nxt: dict[str, Any], tunable: frozenset[str]) -> list[str]:
    """Reasons a retry_step needs user confirmation, based on which arguments changed."""
    reasons: list[str] = []
    for key in dict.fromkeys([*original.keys(), *nxt.keys()]):
        old = prop(original, key)
        new = prop(nxt, key)
        if same_value(old, new):
            continue
        if key == "overwrite" and strict_equal(new, True):
            reasons.append("要覆盖已有文件，需要用户确认")
        elif key == "mode":
            old_mode, new_mode = coalesce(old, "fuse"), coalesce(new, "fuse")  # 缺省就是 fuse，写不写 fuse 不算改动
            if old_mode != new_mode:
                reasons.append(
                    f"要把装配方式从 {old_mode} 改成 {new_mode}：最终实体数会变，校验的期望实体数要一起调整，需要用户确认"
                )
        elif key not in tunable:
            reasons.append(f"改动了 {key}（{show_json(old)} -> {show_json(new)}），这不是可以自行调整的内部参数")
    return reasons


def check_repair(raw: Any, *, failed_step: dict[str, Any], document: str) -> dict[str, Any]:
    """Check a CADRepair proposal for a failed step.

    Changes that alter user-given values, relax a validation expectation, or overwrite a file are
    detected here and force needs_user. The model's own flag does not decide that.
    Returns {"errors", "repair"}. `repair.reasons` lists why the user must confirm.
    `repair` is None when there are errors.
    """
    errors = validate(REPAIR_SCHEMA, raw)
    if errors:
        return {"errors": errors, "repair": None}
    repair = copy.deepcopy(raw)
    # The schema does not allow null here, so None means the key is absent (JS: undefined).
    retry = repair.get("retry_step")
    actions = repair["actions"]
    if len(actions) > MAX_REPAIR_ACTIONS:
        errors.append(f"actions 最多 {MAX_REPAIR_ACTIONS} 项")
    has_action = len(actions) > 0 or retry is not None
    if repair["can_auto_repair"] and not has_action:
        errors.append("can_auto_repair 为 true 时必须给出 actions 或 retry_step")
    if not repair["can_auto_repair"] and has_action:
        errors.append("can_auto_repair 为 false 时不能给出 actions 和 retry_step，原因写在 diagnosis 里")

    reasons: list[str] = []
    if retry is not None:
        if retry["step_id"] != failed_step["step_id"]:
            errors.append(f"retry_step.step_id 必须是失败的步骤 {failed_step['step_id']}，实际是 {retry['step_id']}")
        contract = CAD_TOOLS[failed_step["tool"]]
        errors.extend(validate(contract["arguments"], retry["arguments"], "retry_step.arguments"))
        retry_document = prop(retry["arguments"], "document")
        if retry_document is not MISSING and not strict_equal(retry_document, document):
            errors.append(f"retry_step.arguments.document 必须是 {js_str(document)}")
        if not errors:
            if same_value(retry["arguments"], failed_step["arguments"]):
                errors.append("retry_step 的参数与失败时完全相同，等于没有修复")
            else:
                reasons.extend(_guarded_changes(failed_step["arguments"], retry["arguments"], TUNABLE_ARGUMENTS))

    for i, action in enumerate(actions):
        path = f"actions[{i}].arguments"
        args = action["arguments"]
        errors.extend(validate(CAD_TOOLS[action["tool"]]["arguments"], args, path))
        # JS quirk: unlike retry_step, a missing document is an error here, because undefined !== document.
        if not strict_equal(prop(args, "document"), document):
            errors.append(f"{path}.document 必须是 {js_str(document)}")
        if action["tool"] == "cad_move_component":
            # A move keeps the user's dimensions, so the model may do it. A large move, or one off the axis,
            # changes the layout and needs confirmation.
            offset = coalesce(prop(args, "offset"), {})
            x = coalesce(prop(offset, "x"), 0)
            y = coalesce(prop(offset, "y"), 0)
            z = coalesce(prop(offset, "z"), 0)
            distance = math.hypot(x, y, z)
            if distance > MAX_AUTO_MOVE_MM:
                reasons.append(f"要把组件挪动 {js_round(distance)} mm，位移太大，需要用户确认")
            if abs(x) > 0 or abs(y) > 0:
                reasons.append("要把组件挪离轴线（X 或 Y 方向），破坏同轴，需要用户确认")
            # JS quirk: `return` in the forEach callback skips the parameter checks below for a move.
            continue
        component_name = prop(args, "component_name")
        if component_name == "Params":
            reasons.append("要改全局参数（Params），其中可能有用户给定的尺寸")
        for key in coalesce(prop(args, "parameters"), {}):
            if component_name != "Params" and key not in TUNABLE_PROPERTIES:
                reasons.append(f"要改组件 {js_str(component_name)} 的 {key}，这不是可以自行调整的内部参数")

    if errors:
        return {"errors": errors, "repair": None}

    needs_user = repair.get("needs_user") is True or len(reasons) > 0
    repair["needs_user"] = needs_user
    repair["reasons"] = list(dict.fromkeys(reasons))
    if needs_user and not js_truthy(prop(repair, "user_question")):
        # JS quirk: `||` falls back to the diagnosis when the joined reasons are empty.
        repair["user_question"] = f"修复需要你确认：{'；'.join(repair['reasons']) or repair['diagnosis']}。是否同意？"
    return {"errors": errors, "repair": repair}


def check_review(raw: Any) -> dict[str, Any]:
    """Check a CADReview. The verdict must agree with the issue list.

    Returns {"errors", "review"}. `review` is None when there are errors.
    """
    errors = validate(REVIEW_SCHEMA, raw)
    if errors:
        return {"errors": errors, "review": None}
    major = [issue for issue in raw["issues"] if issue["severity"] == "major"]
    if raw["matches"] and major:
        errors.append("matches 为 true，但 issues 里有 major 问题，两者矛盾")
    if not raw["matches"] and len(raw["issues"]) == 0:
        errors.append("matches 为 false 时必须在 issues 里写明问题")
    return {"errors": errors, "review": None if errors else copy.deepcopy(raw)}
