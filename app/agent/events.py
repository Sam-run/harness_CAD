"""页面事件模型（文档 4.3）。与传输方式解耦：SSE 和轮询都消费同一批 dict。

每个事件是一个可 JSON 序列化的 dict，type 取下面几种。字段里不放密钥、节点地址和堆栈。
"""

from __future__ import annotations

from typing import Any

Event = dict[str, Any]


def text(delta: str) -> Event:
    return {"type": "text", "delta": delta}


def tool_start(call_id: str, code: str, n: int) -> Event:
    """n 是本轮第几次运行（从 1 起），页面显示"建模 · 第 N 次"。"""
    return {"type": "tool_start", "call_id": call_id, "name": "run_freecad", "code": code, "n": n}


def tool_result(call_id: str, *, ok: bool, summary: dict[str, Any] | None = None, error: dict[str, Any] | None = None, elapsed_s: float | None = None) -> Event:
    return {"type": "tool_result", "call_id": call_id, "ok": ok, "summary": summary or {}, "error": error, "elapsed_s": elapsed_s}


def version(number: int, *, parts: dict[str, Any], changes: dict[str, Any], files: dict[str, str], previews: dict[str, str]) -> Event:
    """files、previews 是 COS 键；页面用的下载地址由 API 层按版本号换成接口 URL，所以这里不放地址。"""
    return {"type": "version", "version": number, "parts": parts, "changes": changes, "files": sorted(files), "previews": sorted(previews)}


def done(message_id: int | None = None) -> Event:
    return {"type": "done", "message_id": message_id}


def error(message: str) -> Event:
    return {"type": "error", "message": message}
