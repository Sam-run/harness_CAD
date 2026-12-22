"""把一次建模产出的文件和预览图存进 COS，键布局见 app/storage/keys.py 的 version_file_key。"""

from __future__ import annotations

import asyncio
from typing import Any

from app.storage.cos import CosStorage
from app.storage.keys import version_file_key, version_preview_key

_CONTENT_TYPES = {
    "FCStd": "application/octet-stream",
    "STEP": "application/octet-stream",
    "STL": "model/stl",
    "GLB": "model/gltf-binary",
    "DXF": "application/dxf",
}


async def store_version_files(
    storage: CosStorage,
    session_id: str,
    version: int,
    models: dict[str, bytes],
    previews: dict[str, bytes],
) -> tuple[dict[str, str], dict[str, str]]:
    """上传模型文件和预览图，返回 ({格式: COS 键}, {视角: COS 键})。

    COS 客户端是同步的，放到线程里执行，不阻塞事件循环。键不合法（版本号、格式、视角不在布局内）时抛 InvalidStorageInput。
    """
    files: dict[str, str] = {}
    shots: dict[str, str] = {}

    def upload() -> None:
        for fmt, data in models.items():
            key = version_file_key(session_id, version, fmt)
            storage.put_bytes(key, data, _CONTENT_TYPES[fmt])
            files[fmt] = key
        for view, data in previews.items():
            key = version_preview_key(session_id, version, view)
            storage.put_bytes(key, data, "image/png")
            shots[view] = key

    await asyncio.to_thread(upload)
    return files, shots


def summarize(files: dict[str, str], previews: dict[str, str]) -> dict[str, Any]:
    return {"files": sorted(files), "previews": sorted(previews)}
