"""对话历史的图片处理（文档 4.1、4.4）。

工具返回里的预览图每次约几十 KB，多轮后会撑爆输入，也会让落库的历史越来越大。两处处理：
* ProcessHistory 处理器：每次请求模型前，只保留最近一次工具返回里的预览图，更早的换成占位文字；
* 落库前：历史里所有预览图都换成占位，只保留用户上传的原图（后续追问还要参照它）。
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

PREVIEW_MARK = "预览图"
PLACEHOLDER = "（较早一次运行的预览图已省略）"
CODE_PLACEHOLDER = "（这一版的代码已省略，当前版本的完整代码见系统提示）"
TOOL_NAME = "run_freecad"


def _is_preview_part(part: Any) -> bool:
    """预览图跟在工具返回后面，由一段以“预览图”开头的文字和若干图片组成，作为 UserPromptPart。"""
    return (
        isinstance(part, UserPromptPart)
        and isinstance(part.content, list)
        and any(isinstance(x, str) and x.startswith(PREVIEW_MARK) for x in part.content)
    )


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


def _blank_code(part: Any) -> Any:
    """run_freecad 调用里的 code 参数换成占位。参数可能是 JSON 字符串或字典。"""
    if not (isinstance(part, ToolCallPart) and part.tool_name == TOOL_NAME):
        return part
    args = part.args
    if isinstance(args, str):
        try:
            decoded = json.loads(args)
        except ValueError:
            return part
        if isinstance(decoded, dict) and "code" in decoded:
            return dataclasses.replace(part, args=json.dumps({**decoded, "code": CODE_PLACEHOLDER}, ensure_ascii=False))
        return part
    if isinstance(args, dict) and "code" in args:
        return dataclasses.replace(part, args={**args, "code": CODE_PLACEHOLDER})
    return part


def strip_for_storage(messages: list[ModelMessage]) -> list[ModelMessage]:
    """落库用，三件事：

    * 所有预览图换成占位（用户上传的原图不动）；
    * 清掉每条请求上携带的 instructions：它含当前版本的完整代码，pydantic-ai 会写进每条 ModelRequest，不清的话每次请求都存一份；
    * run_freecad 调用里的 code 参数换成占位。否则下一轮历史里留着模型以前提交过的各版代码，
      模型会沿用历史里最近的一份，而不是系统提示里注入的当前版本代码，用户把版本回退到旧版后追问就不会基于旧版（实测过）。
      本轮内模型自己刚提交的代码在落库之前不受影响，只影响下一轮开始时读到的历史。
    """
    out: list[ModelMessage] = []
    for m in messages:
        if isinstance(m, ModelRequest):
            parts = [_blank(p) for p in m.parts] if _has_preview(m) else m.parts
            m = dataclasses.replace(m, parts=parts, instructions=None)  # type: ignore[type-var]
        elif isinstance(m, ModelResponse) and any(isinstance(p, ToolCallPart) and p.tool_name == TOOL_NAME for p in m.parts):
            m = dataclasses.replace(m, parts=[_blank_code(p) for p in m.parts])  # type: ignore[type-var]
        out.append(m)
    return out


def has_tool_return(messages: list[ModelMessage]) -> bool:
    return any(isinstance(p, ToolReturnPart) for m in messages if isinstance(m, ModelRequest) for p in m.parts)
