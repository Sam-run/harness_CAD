"""对话 Agent：Kimi 与用户的多轮对话，澄清问题用 deferred 工具挂起。

流程：
1. 用户发消息 → run_turn 调用 Agent，Agent 可能调用 ask_user。
2. ask_user 抛出 CallDeferred，本轮结束，返回 pending 状态和问题选项给前端。
3. 用户作答（或跳过）→ resume_turn 携带 DeferredToolResults 续跑。

对话历史（pydantic-ai 的 ModelMessage）整条序列化后存在 chat_states 表里，续跑时还原，
因此服务重启后仍能接着问。

工具只做三件事：提问（ask_user）、查看当前状态（get_state）、写回尺寸（confirm_dimensions）。
规划和建模不在对话里触发，仍由页面按钮完成，避免模型在不适当的时候启动耗时的动作。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic_ai import (
    Agent,
    CallDeferred,
    DeferredToolRequests,
    DeferredToolResults,
    ModelRetry,
    RunContext,
)
from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter

from app.config import Settings
from app.llm.client import kimi_model, model_settings

MAX_CHAT_TOKENS = 3000
CHAT_TIMEOUT_S = 180.0
MAX_ROUNDS = 8

# ask_user 的选项。有候选值的尺寸三个都可选；没有候选值的尺寸没有“采用”。
CHOICE_ADOPT = "采用候选值"
CHOICE_REESTIMATE = "让 Agent 再估一次"
CHOICE_SKIP = "跳过"
OPTIONS_ESTIMATED = [CHOICE_ADOPT, CHOICE_REESTIMATE, CHOICE_SKIP]
OPTIONS_UNKNOWN = [CHOICE_REESTIMATE, CHOICE_SKIP]

CHAT_INSTRUCTIONS = """你是 AI CAD 设计助手，负责和用户确认建模需求。

规则：
- 需要用户确认某个尺寸时，必须调用 ask_user 提问，不要用普通文字提问。每次只问一项。
  有候选值的尺寸，options 固定为 ["采用候选值", "让 Agent 再估一次", "跳过"]；没有候选值的尺寸，options 固定为 ["让 Agent 再估一次", "跳过"]。
- 提问顺序：先问有候选值的尺寸（source 为 estimated），全部问完后再问没有候选值的尺寸（source 为 unknown）。
- ask_user 的 component_id 和 name 必须与下面待确认列表中的写法完全一致。
- 用户选择“采用候选值”后，调用 confirm_dimensions，component_id、name 与列表一致，value 用候选值；
  选择“跳过”时不要替用户填数值，也不要调用 confirm_dimensions。
- 用户选择“让 Agent 再估一次”时，系统已经重新估算过，工具结果会写明新的候选值。不要自己编数值，也不要调用 confirm_dimensions，
  对同一项再调用一次 ask_user，问题里写出新的候选值，让用户决定采用、再估或跳过。
- 不要自行调用规划或建模，这些由用户在页面上点击。
- 回答用中文，简短。

待确认列表（component_id、name、候选值，单位 mm）：
{pending_list}
"""


@dataclass
class ChatContext:
    """一次对话运行时可用的状态。tools 写入 pending_writes，由调用方在运行结束后落库。"""

    session_id: str
    # 页面上待确认的尺寸（分析结果中 source 为 estimated 或 unknown 的项）
    pending: list[dict[str, Any]] = field(default_factory=list)
    # 本轮 confirm_dimensions 写入的值，格式与 apply_confirmations 的输入一致
    confirmations: list[dict[str, Any]] = field(default_factory=list)
    questions: list[dict[str, Any]] = field(default_factory=list)
    # 已经提问过的待确认项，用于判断无候选值的尺寸是否可以问
    asked: list[dict[str, Any]] = field(default_factory=list)


def _pending_list_text(pending: list[dict[str, Any]]) -> str:
    """待确认列表的文字版，放进系统提示，让模型用准确的 component_id 和 name 提问和写回。"""
    if not pending:
        return "（当前没有待确认的尺寸）"
    return "\n".join(
        f"- {p['component_id']}.{p['name']}：source={p['source']}，"
        + ("无候选值" if p["source"] == "unknown" else f"候选值 {p.get('value')}")
        for p in pending
    )


def build_agent(pending: list[dict[str, Any]]) -> Agent[ChatContext, str | DeferredToolRequests]:
    instructions = CHAT_INSTRUCTIONS.replace("{pending_list}", _pending_list_text(pending))
    agent: Agent[ChatContext, str | DeferredToolRequests] = Agent(
        output_type=[str, DeferredToolRequests],
        instructions=instructions,
    )

    @agent.output_validator
    async def reject_text_question(ctx: RunContext[ChatContext], output: str | DeferredToolRequests) -> str | DeferredToolRequests:
        """待确认尺寸还没处理时，不接受纯文字回复：模型必须用 ask_user 提问，否则页面没有选项可点。

        已经写回过尺寸、或没有待确认项时，文字回复放行（这是正常的收尾）。
        """
        if isinstance(output, str) and ctx.deps.pending and not ctx.deps.confirmations:
            raise ModelRetry("待确认的尺寸还没有处理，请调用 ask_user 提问，不要用普通文字提问。")
        return output

    @agent.tool
    async def ask_user(
        ctx: RunContext[ChatContext],
        component_id: str,
        name: str,
        question: str,
        options: list[str],
    ) -> str:
        """向用户提问某个待确认的尺寸。本轮暂停，等待用户作答。

        component_id 和 name 必须与待确认列表中的一项完全一致。
        有候选值的尺寸（estimated）options 只能是 ["采用候选值", "让 Agent 再估一次", "跳过"]，必须先问；
        没有候选值的（unknown）options 只能是 ["让 Agent 再估一次", "跳过"]，只能在有候选值的问完之后再问。
        """
        target = next(
            (p for p in ctx.deps.pending if p["component_id"] == component_id and p["name"] == name),
            None,
        )
        if target is None:
            raise ModelRetry(f"{component_id}.{name} 不在待确认列表里，请使用列表中的写法")
        allowed = OPTIONS_UNKNOWN if target["source"] == "unknown" else OPTIONS_ESTIMATED
        if sorted(options) != sorted(allowed):
            raise ModelRetry("这一项的 options 只能是：" + "、".join(allowed))
        if target["source"] == "unknown":
            # 无候选值的尺寸放在最后问：还有有候选值且未问过的尺寸时，先让模型问那些。
            remaining = [
                p for p in ctx.deps.pending
                if p["source"] == "estimated" and p not in ctx.deps.asked
            ]
            if remaining:
                nxt = remaining[0]
                raise ModelRetry(
                    f"还有有候选值的尺寸没有问，无候选值的尺寸放在最后。下一项应为 {nxt['component_id']}.{nxt['name']}。"
                )
        ctx.deps.asked.append(target)
        ctx.deps.questions.append({"question": question, "options": options, "component_id": component_id, "name": name})
        raise CallDeferred(
            metadata={"question": question, "options": options, "component_id": component_id, "name": name},
            kind="question",
        )

    @agent.tool
    async def confirm_dimensions(ctx: RunContext[ChatContext], component_id: str, name: str, value: float) -> str:
        """写回一项用户确认的尺寸。只能写回待确认列表里已有的项。"""
        keys = {(p["component_id"], p["name"]) for p in ctx.deps.pending}
        if (component_id, name) not in keys:
            return json.dumps({"ok": False, "error": f"{component_id}.{name} 不在待确认列表里"}, ensure_ascii=False)
        ctx.deps.confirmations.append({"component_id": component_id, "name": name, "value": value})
        return json.dumps({"ok": True}, ensure_ascii=False)

    return agent


def history_to_json(history: list[ModelMessage]) -> str:
    return ModelMessagesTypeAdapter.dump_json(history).decode("utf-8")


def history_from_json(text: str) -> list[ModelMessage]:
    return ModelMessagesTypeAdapter.validate_json(text)


@dataclass
class TurnOutcome:
    """一轮对话的结果。status 为 done（Agent 给出文字回复）或 waiting（等待用户作答）。"""

    status: str
    text: str = ""
    questions: list[dict[str, Any]] = field(default_factory=list)
    call_ids: list[str] = field(default_factory=list)
    history_json: str = "[]"
    confirmations: list[dict[str, Any]] = field(default_factory=list)


Runner = Callable[..., Any]


async def run_turn(
    *,
    settings: Settings,
    session_id: str,
    pending: list[dict[str, Any]],
    prompt: str,
    history_json: str = "[]",
) -> TurnOutcome:
    """运行一轮新消息。history_json 是之前的对话历史（没有则为空列表）。"""
    agent = build_agent(pending)
    deps = ChatContext(session_id=session_id, pending=pending)
    history = history_from_json(history_json)
    settings_dict = model_settings(max_tokens=MAX_CHAT_TOKENS, temperature=None, thinking=False)
    async with kimi_model(timeout_s=CHAT_TIMEOUT_S, settings=settings) as model:
        result = await agent.run(
            prompt,
            message_history=history or None,
            deps=deps,
            model=model,
            model_settings=settings_dict,
        )
    return _outcome(result, deps)


async def resume_turn(
    *,
    settings: Settings,
    session_id: str,
    pending: list[dict[str, Any]],
    history_json: str,
    answers: dict[str, str],
) -> TurnOutcome:
    """用户作答后续跑。answers 的键为 tool_call_id，值为选项文字（采用候选值 或 跳过）。"""
    agent = build_agent(pending)
    deps = ChatContext(session_id=session_id, pending=pending)
    history = history_from_json(history_json)
    results = DeferredToolResults(calls={call_id: value for call_id, value in answers.items()})
    settings_dict = model_settings(max_tokens=MAX_CHAT_TOKENS, temperature=None, thinking=False)
    async with kimi_model(timeout_s=CHAT_TIMEOUT_S, settings=settings) as model:
        result = await agent.run(
            message_history=history,
            deferred_tool_results=results,
            deps=deps,
            model=model,
            model_settings=settings_dict,
        )
    return _outcome(result, deps)


def _outcome(result: Any, deps: ChatContext) -> TurnOutcome:
    output = result.output
    history_json = history_to_json(result.all_messages())
    if isinstance(output, DeferredToolRequests):
        calls = list(output.calls)
        return TurnOutcome(
            status="waiting",
            questions=[{"call_id": c.tool_call_id, **(c.args_as_dict() if hasattr(c, "args_as_dict") else {})} for c in calls],
            call_ids=[c.tool_call_id for c in calls],
            history_json=history_json,
            confirmations=list(deps.confirmations),
        )
    return TurnOutcome(
        status="done",
        text=str(output),
        history_json=history_json,
        confirmations=list(deps.confirmations),
    )
