"""对话历史的图片处理。

工具返回里的预览图每次约几十 KB，多轮后会撑爆输入，也会让落库的历史越来越大。两处处理：
* ProcessHistory 处理器：每次请求模型前，只保留最近一次工具返回里的预览图，更早的换成占位文字（只作用于本轮内）；
* 落库前：丢掉所有 run_freecad 的调用、返回和预览图，只留用户消息（含上传的原图，后续追问还要参照它）和模型说过的话。
"""

from __future__ import annotations

import dataclasses
from typing import Any

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from app.agent.draft import looks_like_draft

PREVIEW_MARK = "预览图"
PLACEHOLDER = "（较早一次运行的预览图已省略）"
TOOL_NAME = "run_freecad"


def _is_preview_part(part: Any) -> bool:
    """预览图跟在工具返回后面，由一段以“预览图”开头的文字和若干图片组成，作为 UserPromptPart。"""
    return (
        isinstance(part, UserPromptPart)
        and isinstance(part.content, list)
        and any(isinstance(x, str) and x.startswith(PREVIEW_MARK) for x in part.content)
    )


def _is_blanked_preview(part: Any) -> bool:
    """已经被 keep_latest_preview 换成占位文字的预览。run.all_messages() 里的旧预览就是这个样子。"""
    return isinstance(part, UserPromptPart) and part.content == [PLACEHOLDER]


def _blank(part: Any) -> Any:
    return dataclasses.replace(part, content=[PLACEHOLDER]) if _is_preview_part(part) else part


def _has_preview(message: ModelMessage) -> bool:
    return isinstance(message, ModelRequest) and any(_is_preview_part(p) for p in message.parts)


def keep_latest_preview(messages: list[ModelMessage]) -> list[ModelMessage]:
    """只保留最近一次预览图，更早的换成占位。返回新列表，不改入参。"""
    last = max((i for i, m in enumerate(messages) if _has_preview(m)), default=None)
    out: list[ModelMessage] = []
    for i, message in enumerate(messages):
        if i != last and _has_preview(message):
            message = dataclasses.replace(message, parts=[_blank(p) for p in message.parts])  # type: ignore[type-var]
        out.append(message)
    return out


def _drop_drafts(parts: list[Any]) -> list[Any]:
    """去掉被写进正文的英文思考草稿（见 app/agent/draft.py）。最后一项是给用户的回复，不动。"""
    return [p for i, p in enumerate(parts) if i == len(parts) - 1 or not (isinstance(p, TextPart) and looks_like_draft(p.content))]


def _drop_run_freecad(message: ModelMessage, call_ids: set[str]) -> ModelMessage | None:
    """去掉一条消息里属于 run_freecad 的部分（调用、返回、重试提示、预览图）。去完没有内容就返回 None。

    调用和它的返回必须一起走：只剩调用没有返回，或只剩返回没有调用，接口都会拒绝。
    """
    if isinstance(message, ModelRequest):
        kept = [
            p
            for p in message.parts
            if not (
                _is_preview_part(p)
                or _is_blanked_preview(p)
                or (isinstance(p, (ToolReturnPart, RetryPromptPart)) and (p.tool_name == TOOL_NAME or p.tool_call_id in call_ids))
            )
        ]
        return dataclasses.replace(message, parts=kept) if kept else None  # type: ignore[type-var]
    if isinstance(message, ModelResponse):
        # 先在原回复上去草稿：此时草稿后面还跟着工具调用，调用丢掉以后它就成了最后一项，再判断就认不出来了
        kept = [p for p in _drop_drafts(list(message.parts)) if not (isinstance(p, ToolCallPart) and p.tool_name == TOOL_NAME)]
        # 只剩思考内容的回复没有可留的东西
        return dataclasses.replace(message, parts=kept) if any(not isinstance(p, ThinkingPart) for p in kept) else None  # type: ignore[type-var]
    return message


def strip_for_storage(messages: list[ModelMessage]) -> list[ModelMessage]:
    """落库用，三件事：

    * 丢掉所有 run_freecad 的调用、返回和预览图，只留用户消息（含用户上传的原图）和模型说过的话。
      留着旧调用有两个坏处：模型会照抄历史里自己的调用参数（连被省略的代码占位符也抄，提交一份空代码白白浪费一次运行），
      也会沿用历史里最近的一份代码，而不是系统提示里注入的当前版本代码，用户把版本回退后追问就不会基于旧版。
      当前版本的代码、零件和变化清单由系统提示提供，不依赖历史；
    * 清掉每条请求上携带的 instructions：它含当前版本的完整代码，pydantic-ai 会写进每条 ModelRequest，不清的话每次请求都存一份；
    * 丢掉调用后，相邻的几条模型回复合成一条，免得出现连续的助手消息；
    * 丢掉写进正文的英文思考草稿（线上出现过网关把思考放进 content，一轮三段共 4.5 万字符被存进历史，下一轮又发回给模型）。
    本轮内模型自己刚做的调用在落库之前不受影响，只影响下一轮开始时读到的历史。幂等：对已经处理过的历史再处理一次结果不变。
    """
    call_ids = {p.tool_call_id for m in messages if isinstance(m, ModelResponse) for p in m.parts if isinstance(p, ToolCallPart) and p.tool_name == TOOL_NAME}
    out: list[ModelMessage] = []
    for m in messages:
        m = _drop_run_freecad(m, call_ids)  # type: ignore[assignment]
        if m is None:
            continue
        if isinstance(m, ModelRequest):
            m = dataclasses.replace(m, instructions=None)  # type: ignore[type-var]
        if out and isinstance(m, ModelResponse) and isinstance(out[-1], ModelResponse):
            m = dataclasses.replace(m, parts=_drop_drafts([*out.pop().parts, *m.parts]))  # type: ignore[attr-defined]
        out.append(m)
    return out


def has_tool_return(messages: list[ModelMessage]) -> bool:
    return any(isinstance(p, ToolReturnPart) for m in messages if isinstance(m, ModelRequest) for p in m.parts)
