"""建模结果文件路由：把节点上导出的模型文件（GLB、STL 等）读回给浏览器。

GET /api/sessions/{id}/build/{task_id}/files/{fmt}

路径不由调用方给出。路由只接收格式（GLB、STL、STEP、FCStd、PNG），在建模任务的导出清单里找到
对应的文件，再用 app.services.result.model_file_path 核对它确实在节点数据根的 models/ 下，
然后经 SSH 读出字节返回。因此即使请求被篡改，也只能读到本次导出清单里列出的文件。
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path, Request
from fastapi.responses import Response

from app.api.build import build_record, node_data_root, node_target
from app.api.deps import SessionId, SessionRepo, SettingsDep, require_active_session
from app.sandbox.client import KIND_NOT_FOUND, SandboxError
from app.sandbox.ssh import SshSandboxClient
from app.services import node_jobs
from app.services.result import EXPORT_EXTS, model_file_path

router = APIRouter(prefix="/api/sessions", tags=["files"])

BUILD_TASK_ID_PATTERN = r"^build-[0-9a-f]{12}$"
FILE_NOT_FOUND_MESSAGE = "导出文件不存在，请确认建模已完成并导出"
FILE_READ_FAILED_MESSAGE = "读取导出文件失败，节点可能暂时不可用，请稍后重试"

# 浏览器端按格式取 Content-Type。GLB 用 model/gltf-binary，其余为二进制流。
CONTENT_TYPES: dict[str, str] = {
    "GLB": "model/gltf-binary",
    "STL": "model/stl",
    "STEP": "application/step",
    "FCStd": "application/octet-stream",
    "PNG": "image/png",
}


def _export_path(record: Any, fmt: str) -> str | None:
    """建模结果里某个格式导出文件的路径。没有导出该格式或路径不合法时返回 None。"""
    result = record.result if isinstance(record.result, dict) else {}
    steps = result.get("steps", []) if isinstance(result, dict) else []
    data_root = node_data_root()
    for step in steps:
        if step.get("tool") != "cad_export" or step.get("state") != "COMPLETED":
            continue
        for f in (step.get("result") or {}).get("files", []):
            if f.get("format") != fmt:
                continue
            path = model_file_path(data_root, f.get("path"), EXPORT_EXTS.get(fmt))
            if path is not None:
                return path
    return None


@router.get("/{session_id}/build/{task_id}/files/{fmt}")
async def get_build_file(
    session_id: SessionId,
    task_id: Annotated[str, Path(pattern=BUILD_TASK_ID_PATTERN)],
    fmt: Annotated[str, Path(pattern=r"^(GLB|STL|STEP|FCStd|PNG)$")],
    request: Request,
    repo: SessionRepo,
    settings: SettingsDep,
) -> Response:
    """返回建模任务导出的一个文件。格式不在白名单、或本次没有导出该格式时返回 404。"""
    await require_active_session(repo, session_id)
    record = build_record(request, session_id, task_id)
    path = _export_path(record, fmt)
    if path is None:
        raise HTTPException(status_code=404, detail=FILE_NOT_FOUND_MESSAGE)

    client = SshSandboxClient(node_target(settings))
    try:
        data = await node_jobs.read_file(client, path)
    except SandboxError as exc:
        # 文件在节点上已被清理：按不存在处理。其他失败（连接、超时）按节点暂时不可用处理。
        if exc.kind == KIND_NOT_FOUND:
            raise HTTPException(status_code=404, detail=FILE_NOT_FOUND_MESSAGE) from None
        raise HTTPException(status_code=503, detail=FILE_READ_FAILED_MESSAGE) from None
    except OSError:
        raise HTTPException(status_code=503, detail=FILE_READ_FAILED_MESSAGE) from None

    return Response(
        content=data,
        media_type=CONTENT_TYPES[fmt],
        headers={"Cache-Control": "private, max-age=300"},
    )
