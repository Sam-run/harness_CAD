"""一轮对话：加载历史、注入当前版本代码、运行 agent、把 pydantic-ai 事件转成页面事件、返回新历史。

不碰数据库和节点：历史、当前版本、Backend 都由调用方（接口层）传入。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic_ai import Agent, UsageLimits
from pydantic_ai.capabilities import ProcessHistory
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.messages import (
    BinaryContent,
    ModelMessage,
    ModelMessagesTypeAdapter,
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
)
from pydantic_ai.models import Model

from app.agent import events
from app.agent.draft import TextGate
from app.agent.history import keep_latest_preview, strip_for_storage
from app.agent.prompt import MAX_RUNS_PER_TURN, system_prompt
from app.agent.tools import Backend, ModelCodeFailed, TurnDeps, run_freecad
from app.llm.client import to_llm_error
from app.llm.errors import LLMError

# N 次运行至少要 N+1 次模型请求（每次运行一次调用，最后一次收尾）。多出来的是余量：
# 工具参数不合格时的重试、次数用完后模型又去调用工具被拒绝、静态拒绝（最多 MAX_FREE_REJECTIONS 次不计运行次数），这些都占请求但不占运行次数。跟着运行次数走，免得只改一边。
REQUEST_LIMIT = MAX_RUNS_PER_TURN * 3
MAX_TOKENS = 12000


def build_agent() -> Agent[TurnDeps, str]:
    agent: Agent[TurnDeps, str] = Agent(deps_type=TurnDeps, output_type=str, capabilities=[ProcessHistory(keep_latest_preview)])
    agent.tool(run_freecad, sequential=True)
    return agent


def history_to_json(messages: list[ModelMessage]) -> str:
    """落库用：丢掉 run_freecad 的调用、返回和预览图，只留用户消息（含上传的原图）和模型说过的话。"""
    return ModelMessagesTypeAdapter.dump_json(strip_for_storage(messages)).decode("utf-8")


def history_from_json(text: str) -> list[ModelMessage]:
    # 再清一遍：库里早先保存的会话还带着旧的 run_freecad 调用和返回，读出来也要去掉。对新格式的历史是空操作
    return strip_for_storage(ModelMessagesTypeAdapter.validate_json(text))


@dataclass
class TurnResult:
    text: str = ""
    history_json: str = "[]"
    versions: list[int] = field(default_factory=list)
    runs: int = 0
    error: str | None = None  # 面向用户的中文说明；有值时这一轮没有正常结束，history_json 仍是开始前的历史
    usage: dict[str, int] = field(default_factory=dict)


def user_prompt(text: str, images: list[tuple[bytes, str]]) -> list[Any]:
    """用户消息：文字加图片。images 是 [(字节, 媒体类型)]。"""
    content: list[Any] = [text] if text else []
    content += [BinaryContent(data=data, media_type=media_type) for data, media_type in images]
    return content


async def run_turn(
    *,
    model: Model,
    model_settings: dict[str, Any] | None,
    backend: Backend,
    emit: Callable[[dict[str, Any]], None],
    text: str,
    images: list[tuple[bytes, str]],
    history_json: str = "[]",
    current_version: int | None = None,
    current_code: str | None = None,
    current_parts: dict[str, Any] | None = None,
    max_runs: int = MAX_RUNS_PER_TURN,
    agent: Agent[TurnDeps, str] | None = None,
    secrets: tuple[str, ...] = (),
    timeout_s: float = 300.0,
) -> TurnResult:
    """运行一轮对话。事件通过 emit 同步推出（调用方把它接到队列）。

    失败（模型错误、节点失败）时不抛异常：发出 error 事件，返回带 error 的 TurnResult，history_json 保持为开始前的历史，
    这样用户可以重新发送。已经产出的版本不受影响（它们在工具里已经落库）。取消（CancelledError）会向上传递。
    """
    agent = agent or build_agent()
    history = history_from_json(history_json)
    deps = TurnDeps(backend=backend, emit=emit, previous_parts=current_parts, max_runs=max_runs)
    result = TurnResult(history_json=history_json)
    gate = TextGate()
    try:
        async with agent.run_stream_events(
            user_prompt(text, images),
            message_history=history,
            instructions=system_prompt(current_version, current_code),
            deps=deps,
            model=model,
            model_settings=model_settings,
            usage_limits=UsageLimits(request_limit=REQUEST_LIMIT),
        ) as stream:
            async for event in stream:
                delta = _gated_text(gate, event)
                if delta:
                    emit(events.text(delta))
                elif type(event).__name__ == "AgentRunResultEvent":
                    run = event.result
                    result.history_json = history_to_json(run.all_messages())
                    usage = run.usage
                    result.usage = {"requests": usage.requests, "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens}
                    result.text = run.output
    except asyncio.CancelledError:
        raise
    except ModelCodeFailed as exc:
        result.error = str(exc)
    except LLMError as exc:
        result.error = str(exc)
    except UsageLimitExceeded:
        # 不是模型服务的错，不能走 to_llm_error（那里会落到“Kimi 服务调用失败”）
        result.error = request_limit_message(deps.versions)
    except Exception as exc:  # noqa: BLE001  模型和网络的异常类型很多，统一成一句中文，不带堆栈和地址
        result.error = str(to_llm_error(exc, secrets=secrets, timeout_s=timeout_s))
    result.versions = list(deps.versions)
    result.runs = deps.runs
    if result.error:
        emit(events.error(result.error))
    elif deps.runs >= deps.max_runs:
        # 次数用完时模型的收尾说法不可靠（曾说“无法生成可下载模型”，其实已有版本），由这里补一句固定说明
        note = runs_exhausted_note(deps.max_runs, deps.versions, current_version)
        delta = f"\n\n{note}" if result.text.strip() else note
        result.text += delta
        emit(events.text(delta))
    return result


def request_limit_message(versions: list[int]) -> str:
    """模型请求次数超过 REQUEST_LIMIT 时给用户的说明。"""
    saved = f"本轮已保存的 v{versions[-1]} 不受影响，可以直接下载。" if versions else "本轮没有生成新版本。"
    return f"这一轮的模型请求次数达到上限（{REQUEST_LIMIT} 次），已停止。{saved}可以再发一次消息继续。"


def runs_exhausted_note(max_runs: int, versions: list[int], current_version: int | None) -> str:
    """运行次数用完时追加在回复末尾的固定说明：这一轮留下了哪个版本、怎么继续。"""
    if versions:
        return f"本轮已用完 {max_runs} 次运行。最新结果已保存为 v{versions[-1]}，可以直接下载；想继续调整，回复“继续”或说明要改的地方。"
    kept = f"当前仍是 v{current_version}" if current_version is not None else "还没有可下载的模型"
    return f"本轮已用完 {max_runs} 次运行，都没有成功，没有生成新版本，{kept}。可以回复“继续”让我接着改，或换个说法描述要改的地方。"


def _gated_text(gate: TextGate, event: Any) -> str:
    """这个事件现在可以发给页面的文字。英文思考草稿被网关写进正文时由 TextGate 扣住，见 app/agent/draft.py。"""
    if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
        gate.reset(event.index)
        return gate.feed(event.index, event.part.content)
    if isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
        return gate.feed(event.index, event.delta.content_delta)
    if isinstance(event, PartEndEvent) and isinstance(event.part, TextPart):
        return gate.end(event.index, has_next=event.next_part_kind is not None)
    return ""

