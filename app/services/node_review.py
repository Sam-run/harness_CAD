"""预览自评与修复方案的纯逻辑：路径核对、图片读取、修复记录。

和 lib/freecad-store.js 的 previewPath、lib/progress.js 的 reviewGate 语义保持一致。
这里不做网络 IO，节点读取由调用方传入的 reader 完成，便于测试。
"""

from __future__ import annotations

import posixpath
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from app.llm.agents import ImageInput

# 与 lib/freecad-store.js 的 MAX_PREVIEW_BYTES 一致：单张预览图的大小上限。
MAX_PREVIEW_BYTES = 3 * 1024 * 1024
# 与 lib/progress.js 的 MAX_REPAIRS 一致：一条建模链最多自动修复 3 次。
MAX_REPAIRS = 3

Reader = Callable[[str], Awaitable[bytes]]


def preview_path_ok(data_root: str, path: Any) -> bool:
    """预览图必须在 <数据根>/models/previews/ 下，且扩展名为 .png。

    路径来自节点上的任务记录，仍然要核对，防止越界读取节点上的其他文件。
    """
    if not isinstance(path, str):
        return False
    base = posixpath.normpath(posixpath.join(data_root, "models", "previews")) + "/"
    full = posixpath.normpath(path)
    return full.startswith(base) and full.endswith(".png")


async def load_preview_images(
    read: Reader,
    data_root: str,
    files: Sequence[dict[str, Any]],
    sniff: Callable[[bytes], str | None],
) -> list[ImageInput]:
    """读取渲染结果里的预览图。路径不合法、过大、或不是 PNG 的直接跳过。

    files 是 cad_render_preview 结果里的 files 列表，每项含 view 和 path。
    """
    images: list[ImageInput] = []
    for item in files:
        path = item.get("path")
        if not preview_path_ok(data_root, path):
            continue
        data = await read(path)
        if len(data) > MAX_PREVIEW_BYTES:
            continue
        if sniff(data) != "image/png":
            continue
        images.append(ImageInput(media_type="image/png", data=data, view=str(item.get("view", ""))))
    return images


def scene_summary(scene: dict[str, Any]) -> str:
    """Scene 的摘要，给预览自评用。与 lib/tools.js 的 sceneSummary 格式一致。"""
    dims = [
        f"{d.get('component_id')}.{d.get('name')}={d.get('value')}{d.get('unit', '')}"
        for d in scene.get("dimensions", [])[:60]
    ]
    parts = []
    for c in scene.get("components", [])[:30]:
        count = f" ×{c['count']}" if c.get("count") else ""
        parts.append(f"{c.get('id')}（{c.get('name')}，{c.get('geometry_type')}{count}）")
    return f"类型：{scene.get('machine_type')}\n组件：{'；'.join(parts)}\n尺寸：{'；'.join(dims)}"


def review_gate(review: dict[str, Any] | None, decision: str | None) -> dict[str, Any]:
    """预览闸门。与 lib/progress.js 的 reviewGate 对齐：

    - 自评通过（matches 为 true，且没有 major 问题）放行；
    - 自评有问题时，只有用户明确接受（accepted）或跳过（skipped）才放行；
    - 没有自评结论时，闸门关闭；只有用户明确跳过（skipped）才放行。
    """
    if review is None:
        # 自评没有结论（模型调用失败、预览读不到）时，只有用户明确决定跳过才放行，与 lib/progress.js 一致。
        # accepted 是“接受自评发现的问题”，没有自评就没有问题可接受，不放行。
        if decision == "skipped":
            return {"open": True, "status": "skipped"}
        return {"open": False, "status": "not_reviewed"}
    has_major = any(i.get("severity") == "major" for i in review.get("issues", []))
    if review.get("matches") is True and not has_major:
        return {"open": True, "status": "passed"}
    if decision in ("accepted", "skipped"):
        return {"open": True, "status": decision}
    return {"open": False, "status": "blocked"}


def repair_entry(repair: dict[str, Any], step_id: str, at: str) -> dict[str, Any]:
    """一条修复记录。和 lib/tools.js 写进 repair_log 的字段一致。"""
    return {
        "at": at,
        "step_id": step_id,
        "diagnosis": repair.get("diagnosis"),
        "strategy": repair.get("strategy"),
        "can_auto_repair": repair.get("can_auto_repair"),
        "needs_user": repair.get("needs_user"),
        "actions": repair.get("actions", []),
        "retry_step": repair.get("retry_step"),
    }
