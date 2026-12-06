"""重新估算的共用逻辑：HTTP 路由（按整体尺寸重估、单项推荐）和对话里的“让 Agent 再估一次”都走这里。

只做“调用模型 + 合并回 Scene”，不碰数据库和任务注册表，落库由调用方负责。
estimate 是估算函数（app.llm.reestimate_scene 或测试里的替身），由调用方传入，方便各自替换。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from app.contracts import apply_estimates, scene_envelope


async def reestimate_and_merge(
    *,
    estimate: Callable[..., Awaitable[Any]],
    source: Any,
    targets: list[dict[str, Any]],
    new_envelope: dict[str, float] | None,
    request_text: str,
    images: Sequence[Any],
    settings: Any,
) -> tuple[Any, dict[str, Any]]:
    """对 targets 重新估算并合并。返回 (模型调用结果, apply_estimates 的返回值)。

    source 是分析任务记录。约束用的包络 = Scene 里已确定的包络，再用 new_envelope 覆盖。
    合并以模型返回这一刻 source.result 的最新内容为准：估算期间用户确认的尺寸不会被覆盖。
    """
    scene = source.result
    merged_envelope = {**scene_envelope(scene), **(new_envelope or {})}
    result = await estimate(
        scene=scene,
        request=request_text,
        targets=targets,
        envelope=merged_envelope or None,
        images=list(images),
        settings=settings,
    )
    latest = source.result if isinstance(source.result, dict) else scene
    merged = apply_estimates(latest, result.value["estimates"], new_envelope or None, result.value["notes"])
    return result, merged
