"""把 agent 一轮对话接到真实的节点、数据库和 COS。

接口层只做校验和启动，这里负责一轮的完整流程：读历史和当前版本、读图、运行 agent、落版本、落历史、落消息。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi.concurrency import run_in_threadpool

from app.agent import events
from app.agent.deviation import attach_deviation, check_profile
from app.agent.measure import measurement_text
from app.agent.runner import TurnResult, run_turn
from app.agent.tools import ModelCodeFailed, RunOutcome, SavedVersion
from app.config import Settings
from app.db.chat import ChatState, PgChatRepository
from app.db.versions import VersionRepository
from app.llm.client import kimi_model, model_settings
from app.observability import cls as cls_log
from app.sandbox.client import SandboxError
from app.sandbox.ssh import SshSandboxClient
from app.services import node_jobs
from app.services.version_files import store_version_files
from app.storage.attachments import attachment_id, sniff_media_type
from app.storage.keys import session_attachment_key

EMPTY_HISTORY = ChatState().history_json
MODEL_TIMEOUT_S = 300.0
MAX_OUTPUT_TOKENS = 12000
NODE_FAILED_MESSAGE = "建模节点暂时不可用，请稍后重试"
STORE_FAILED_MESSAGE = "保存模型文件失败，请稍后重试"

logger = logging.getLogger(__name__)


def _log_node_error(stage: str, session_id: str, turn_id: str, exc: BaseException) -> None:
    """记录节点通信失败的原因。向上抛 ModelCodeFailed 时原始异常被丢掉，日志是唯一的线索。

    SandboxError 的消息不含密钥，可以记；OSError 的消息可能带路径，只记类型。
    """
    detail = str(exc) if isinstance(exc, SandboxError) else ""
    logger.warning(
        "%s失败 session=%s turn=%s 异常=%s kind=%s %s",
        stage, session_id, turn_id, type(exc).__name__, getattr(exc, "kind", None), detail,
    )
    cls_log.emit(
        "node_error", stage=stage, session_id=session_id, turn_id=turn_id,
        error_type=type(exc).__name__, kind=getattr(exc, "kind", None) or "", detail=detail,
    )


def _report_run_failure(session_id: str, turn_id: str, run_index: int, code: str, *, error: dict[str, Any] | None = None, message: str = "", stdout: str = "") -> None:
    """把建模运行失败上报到 CLS。页面不再显示报错，排查靠这条日志。

    error 是 script_runner 的报错字典（type、message、where、hint、trace_tail）；节点任务本身失败时只有 message。
    """
    err = error or {}
    fields = {
        "session_id": session_id, "turn_id": turn_id, "run_index": run_index,
        "error_type": err.get("type") or "NodeError",
        "error_message": err.get("message") or message,
        "where": err.get("where"), "hint": err.get("hint"), "trace_tail": err.get("trace_tail"),
        "stdout": stdout, "code": code,
    }
    cls_log.emit("model_run_failed", **{k: v for k, v in fields.items() if v not in (None, "")})


def document_name(session_id: str, version_hint: str) -> str:
    """节点上本次运行的目录名。每次运行唯一，避免覆盖别人的产物。"""
    return f"{session_id}-{version_hint}"[-64:]


@dataclass
class NodeBackend:
    """Backend 的真实实现。每次成功运行入库一个版本并上传产物。"""

    client: SshSandboxClient
    data_root: str
    storage: Any
    versions: VersionRepository
    session_id: str
    turn_id: str
    ref_mask_b64: str | None = None
    message_id: int | None = None
    # 原图的整体轮廓（节点量出的 profile）。有值时，每次成功运行让节点也量模型的轮廓，在这里比较后写进 result["deviation"]。
    # 由 execute_turn 在第一轮设置，其余情况为 None（不对照）。
    ref_profile: dict[str, Any] | None = None

    async def run(self, code: str, run_index: int) -> RunOutcome:
        doc = document_name(self.session_id, f"{self.turn_id[-8:]}-{run_index}")
        try:
            result = await node_jobs.run_script(
                self.client, self.data_root, code, doc, ref_mask_png_b64=self.ref_mask_b64, profile=self.ref_profile is not None
            )
            if not result.get("ok"):
                _report_run_failure(self.session_id, self.turn_id, run_index, code, error=result.get("error"), stdout=result.get("stdout", ""))
                return RunOutcome(result, {})
            attach_deviation(result, self.ref_profile)
            # 这里只要预览图给模型看；模型文件留到 save_version 再读，避免大文件在失败的轮次里白读一遍
            _, previews = await node_jobs.fetch_script_files(self.client, self.data_root, doc, result, with_models=False)
        except node_jobs.ScriptRunFailed as exc:
            _report_run_failure(self.session_id, self.turn_id, run_index, code, message=str(exc))
            raise ModelCodeFailed(str(exc)) from None
        except (SandboxError, OSError) as exc:
            _log_node_error("运行建模代码", self.session_id, self.turn_id, exc)
            raise ModelCodeFailed(NODE_FAILED_MESSAGE) from None
        result["_document"] = doc
        return RunOutcome(result, previews)

    async def save_version(self, code: str, outcome: RunOutcome, changes: dict[str, Any], replace: int | None = None) -> SavedVersion:
        doc = outcome.result["_document"]
        try:
            models, _ = await node_jobs.fetch_script_files(self.client, self.data_root, doc, outcome.result)
            if replace is None:
                row = await self.versions.create(
                    self.session_id, code=code, parts=outcome.result["parts"], changes=changes, message_id=self.message_id
                )
            else:
                # 同一轮里后来的成功运行覆盖本轮的版本，一轮只留最后一次成功的结果；文件键含版本号，上传时同名覆盖
                row = await self.versions.replace(self.session_id, replace, code=code, parts=outcome.result["parts"], changes=changes)
                if row is None:
                    raise ModelCodeFailed(STORE_FAILED_MESSAGE)
            files, shots = await store_version_files(self.storage, self.session_id, row["version"], models, outcome.previews)
            await self.versions.set_files(self.session_id, row["version"], files, shots)
        except (SandboxError, OSError) as exc:
            _log_node_error("保存版本", self.session_id, self.turn_id, exc)
            raise ModelCodeFailed(NODE_FAILED_MESSAGE) from None
        except Exception as exc:
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise ModelCodeFailed(STORE_FAILED_MESSAGE) from None
        return SavedVersion(row["version"], files, shots)


async def load_images(storage: Any, session_id: str, attachment_ids: list[str]) -> list[tuple[bytes, str]]:
    """读取并核对附件：内容和 ID 一致、是支持的图片。返回 [(字节, 媒体类型)]。"""
    images: list[tuple[bytes, str]] = []
    for aid in attachment_ids:
        key = session_attachment_key(session_id, aid.split(":", 1)[1])
        data = await run_in_threadpool(storage.get_bytes, key)
        media_type = sniff_media_type(data)
        if attachment_id(data) != aid or media_type is None:
            raise ValueError("附件内容与记录不一致")
        images.append((data, media_type))
    return images


async def original_images(session_repo: Any, storage: Any, session_id: str) -> list[tuple[bytes, str]]:
    """会话里用户最早上传的图。历史里已经带着它，这里只在历史为空时（第一轮）不需要；留给评估用。"""
    for message in await session_repo.list_messages(session_id):
        if message["role"] == "user" and message.get("attachment_ids"):
            return await load_images(storage, session_id, list(message["attachment_ids"]))
    return []


async def measure_note(backend: NodeBackend, image: bytes, *, session_id: str, turn_id: str) -> str:
    """让节点从原图量出布局数字，返回追加到第一条消息后面的文字。任何失败都返回空串：量图只是补充，不能让这一轮失败。

    取消（CancelledError）不吞，向上传递。
    """
    try:
        reply = await node_jobs.measure_image(backend.client, backend.data_root, image)
        if not reply.get("ok"):
            logger.info("量图跳过：session=%s turn=%s reason=%s", session_id, turn_id, str(reply.get("reason"))[:200])
            return ""
        return measurement_text(reply["measurement"])
    except (node_jobs.ScriptRunFailed, SandboxError, OSError, KeyError, TypeError, ValueError, IndexError) as exc:
        _log_node_error("量图", session_id, turn_id, exc)
        return ""


async def reference_profile(backend: NodeBackend, image: bytes, *, session_id: str, turn_id: str) -> dict[str, Any] | None:
    """让节点量出原图的整体轮廓，供之后每次运行和模型的轮廓比较。任何失败都返回 None：对照只是补充，不能让这一轮失败。

    节点代码还没更新时，measure_image 忽略 profile 参数，返回的是 measurement 而不是 profile，这里同样按"没有对照"处理。
    取消（CancelledError）不吞，向上传递。
    """
    try:
        reply = await node_jobs.measure_image(backend.client, backend.data_root, image, profile=True)
        if not reply.get("ok"):
            logger.info("轮廓对照跳过：session=%s turn=%s reason=%s", session_id, turn_id, str(reply.get("reason"))[:200])
            return None
        profile = reply.get("profile")
        if profile is None:
            logger.warning("轮廓对照跳过：节点返回里没有 profile，节点代码可能还没更新 session=%s turn=%s", session_id, turn_id)
            return None
        check_profile(profile, "原图")
        return profile
    except (node_jobs.ScriptRunFailed, SandboxError, OSError, KeyError, TypeError, ValueError, IndexError) as exc:
        _log_node_error("量原图轮廓", session_id, turn_id, exc)
        return None


async def execute_turn(
    *,
    settings: Settings,
    emit: Callable[[dict[str, Any]], None],
    session_repo: Any,
    chat_repo: PgChatRepository,
    versions: VersionRepository,
    backend: NodeBackend,
    session_id: str,
    text: str,
    images: list[tuple[bytes, str]],
    attachment_ids: list[str],
    model_factory: Any = None,
) -> TurnResult:
    """一轮对话的完整流程。失败不抛异常（已转成 error 事件）；取消向上传递。"""
    await session_repo.append_message(session_id, role="user", content=text, attachment_ids=attachment_ids)
    state = await chat_repo.load(session_id)
    current = await versions.current(session_id)
    # 量图数字只加给模型看的这一份文字，库里的用户消息（上面）保持用户原话。第一轮之后的历史里已经带着它
    model_text = text
    if settings.measure_image_enabled and images and state.history_json == EMPTY_HISTORY:
        model_text += await measure_note(backend, images[0][0], session_id=session_id, turn_id=backend.turn_id)
    # 只在第一轮对照原图：追问时用户要改的往往就是原图没有的东西（"耳挂再细一点"），再拿原图比会和用户的要求打架
    if settings.deviation_feedback_enabled and images and state.history_json == EMPTY_HISTORY:
        backend.ref_profile = await reference_profile(backend, images[0][0], session_id=session_id, turn_id=backend.turn_id)
    secrets = (settings.llm_base_url.strip(), settings.llm_api_key.get_secret_value())
    factory = model_factory or kimi_model
    async with factory(timeout_s=MODEL_TIMEOUT_S, settings=settings) as model:
        result = await run_turn(
            model=model,
            model_settings=model_settings(max_tokens=MAX_OUTPUT_TOKENS, temperature=None, thinking=settings.thinking_enabled),
            backend=backend,
            emit=emit,
            text=model_text,
            images=images,
            history_json=state.history_json,
            current_version=current["version"] if current else None,
            current_code=current["code"] if current else None,
            current_parts=current["parts"] if current else None,
            secrets=secrets,
            timeout_s=MODEL_TIMEOUT_S,
        )
    if result.error is None:
        await chat_repo.save(session_id, ChatState(history_json=result.history_json))
        reply = await session_repo.append_message(session_id, role="assistant", content=result.text)
        await versions.attach_message(session_id, result.versions, reply["id"])
        emit(events.done(reply["id"]))
    return result
