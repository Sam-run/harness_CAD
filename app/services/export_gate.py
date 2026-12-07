"""交付文件的导出要等预览自评放行（复盘 P5）。

建模分两批提交到节点：
1. 第一批：建模、渲染、校验，以及一个只导出 GLB 的步骤。GLB 只给页面上的 3D 查看器用，不是交付文件；
2. 第二批：交付格式（FCStd、STEP、STL）的导出，等自评通过、或用户接受现状/跳过检查后才提交。

这里是纯函数，只改写计划，不访问节点。
"""

from __future__ import annotations

import copy
from typing import Any

# 这些步骤不改几何。只有排在最后一个改几何步骤之后的 cad_export 才延后，否则导出的是中间状态。
_NON_GEOMETRY_TOOLS = frozenset({"cad_validate", "cad_export", "cad_render_preview"})
VIEWER_FORMAT = "GLB"
_STEP_ID_MAX = 64


def _unique_step_id(base: str, taken: set[str]) -> str:
    candidate = f"{base}_viewer"[:_STEP_ID_MAX]
    while candidate in taken:
        candidate = (candidate[: _STEP_ID_MAX - 1] + "_") if len(candidate) >= _STEP_ID_MAX else candidate + "_"
    return candidate


def split_exports(plan: dict[str, Any]) -> tuple[dict[str, Any], list[int]]:
    """返回 (建模用的计划, 延后提交的步骤下标)。原计划不改。

    延后的步骤是最后一个改几何步骤之后、含交付格式的 cad_export。它原来也导出 GLB 时，
    在它前面插一个只导出 GLB 的步骤留在第一批，它自己只保留交付格式。
    只导出 GLB 的 cad_export 不延后。下标对应返回计划的 steps。
    """
    nxt = copy.deepcopy(plan)
    steps = nxt["steps"]
    last_geometry = max((i for i, s in enumerate(steps) if s.get("tool") not in _NON_GEOMETRY_TOOLS), default=-1)
    taken = {s.get("step_id") for s in steps}
    out: list[dict[str, Any]] = []
    deferred: list[int] = []
    for index, step in enumerate(steps):
        arguments = step.get("arguments") if isinstance(step.get("arguments"), dict) else {}
        formats = list(arguments.get("formats") or []) if step.get("tool") == "cad_export" else []
        delivery = [f for f in formats if f != VIEWER_FORMAT]
        if index > last_geometry and delivery:
            if VIEWER_FORMAT in formats:
                step_id = _unique_step_id(str(step.get("step_id")), taken)
                taken.add(step_id)
                out.append(
                    {
                        "step_id": step_id,
                        "tool": "cad_export",
                        "arguments": {**arguments, "formats": [VIEWER_FORMAT]},
                        "depends_on": list(step.get("depends_on") or []),
                        "note": "只导出 GLB 给页面查看。交付格式等预览自评放行后再导出",
                    }
                )
            arguments["formats"] = delivery
            deferred.append(len(out))
        out.append(step)
    nxt["steps"] = out
    return nxt, deferred
