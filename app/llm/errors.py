"""Kimi 调用的错误类型，以及错误信息的脱敏。

LLMError 的消息会直接给用户和模型看，所以只写中文说明。消息里不含密钥和网关地址；
网关返回的内容最多取 200 个字符。
"""

from __future__ import annotations

import json
from typing import Any

# 网关返回内容进入错误信息前的长度上限（与 lib/kimi.js 的 briefError 一致）
ERROR_TEXT_LIMIT = 200
REDACTED = "***"


class LLMError(Exception):
    """Kimi 调用失败。message 是给用户看的中文说明，可以直接展示。"""


class OutputRejected(LLMError):
    """模型连续多次输出都没有通过校验。调用方可以在消息后面补上具体的校验错误。"""


def redact(text: str, secrets: tuple[str, ...]) -> str:
    """把 secrets 里的每一项替换成 ***。空字符串不替换，避免把整段文字都抹掉。"""
    for secret in secrets:
        if secret:
            text = text.replace(secret, REDACTED)
    return text


def brief_message(body: Any, secrets: tuple[str, ...]) -> str:
    """从网关错误体里取一句简短说明，先脱敏，再截断到 200 个字符。

    对应 lib/kimi.js 的 briefError：优先取 error.message、message、error（字符串）；
    都没有时，取去掉多余空白后的原文。
    """
    parsed: Any = body
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except ValueError:
            pass

    if isinstance(parsed, dict):
        inner = parsed.get("error")
        candidates = [
            inner.get("message") if isinstance(inner, dict) else None,
            parsed.get("message"),
            inner if isinstance(inner, str) else None,
        ]
        for message in candidates:
            if isinstance(message, str) and message:
                return redact(message, secrets)[:ERROR_TEXT_LIMIT]

    if parsed is None:
        return ""
    raw = parsed if isinstance(parsed, str) else json.dumps(parsed, ensure_ascii=False)
    return " ".join(redact(raw, secrets).split())[:ERROR_TEXT_LIMIT]
