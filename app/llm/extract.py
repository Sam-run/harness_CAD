"""从模型回答里取出 JSON 对象。对应 lib/analysis.js 的 extractJson。

兼容两种常见写法：```json 代码块，以及 JSON 前后带多余文字。
取不出来时抛 ValueError，调用方把它转成给模型的修正说明。
"""

from __future__ import annotations

import json
import re
from typing import Any

_FENCED = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


def extract_json(text: str) -> dict[str, Any]:
    """取出回答里的 JSON 对象。没有对象或解析失败时抛 ValueError（中文说明）。"""
    fenced = _FENCED.search(text)
    candidate = fenced.group(1) if fenced else text
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("回答里没有 JSON 对象")
    try:
        value = json.loads(candidate[start : end + 1])
    except ValueError:
        raise ValueError("回答里的 JSON 无法解析") from None
    if not isinstance(value, dict):
        raise ValueError("回答里的 JSON 不是对象")  # noqa: TRY004 — 调用方只捕获 ValueError，统一用它
    return value
