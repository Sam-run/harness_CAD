"""Kimi 模型层：配置、网络重试、结构化 Agent 和中文错误。对应 lib/kimi.js 与 lib/analysis.js。

对外使用：
* analyze_scene、create_plan、propose_repair、review_preview：四类结构化调用；
* LLMError：所有调用失败的统一异常，消息是给用户看的中文说明；
* require_config：检查 KIMI_BASE_URL、KIMI_MODEL、KIMI_API_KEY 是否齐全。

pydantic-ai 和 openai 只在第一次取用上面的名字时才导入（见 __getattr__），所以 import app.llm
本身不需要这些 SDK。LLMError 不依赖 SDK，总是可以直接导入。
"""

from __future__ import annotations

import importlib
from typing import Any

from app.llm.errors import LLMError

# 名字 -> 定义它的子模块。子模块导入了 pydantic-ai，所以放到第一次访问时再导入
_LAZY: dict[str, str] = {
    "AgentResult": "app.llm.agents",
    "ImageInput": "app.llm.agents",
    "analyze_scene": "app.llm.agents",
    "create_plan": "app.llm.agents",
    "propose_repair": "app.llm.agents",
    "reestimate_scene": "app.llm.agents",
    "review_preview": "app.llm.agents",
    "require_config": "app.llm.client",
}

__all__ = [
    "AgentResult",
    "ImageInput",
    "LLMError",
    "analyze_scene",
    "create_plan",
    "propose_repair",
    "reestimate_scene",
    "require_config",
    "review_preview",
]


def __getattr__(name: str) -> Any:
    """第一次访问懒加载的名字时导入对应子模块，并缓存到本模块的全局变量。"""
    module_name = _LAZY.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
