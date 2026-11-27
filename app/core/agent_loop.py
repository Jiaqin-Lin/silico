"""The turn loop: stream an answer, run its tool calls, ask again.

The loop owns no storage and no session. Every decision that needs the outside
world is a hook: context transformation, request preparation, next-turn
preparation, turn completion, and the two message queues.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from .events import (
    AgentEnd,
    AgentEvent,
    AgentStart,
    MessageEnd,
    MessageStart,
    MessageUpdate,
    TurnEnd,
    TurnStart,
)
from .llm import StreamFn, StreamOptions, StreamRequest
from .messages import (
    AssistantContent,
    AssistantMessage,
    Delta,
    Message,
    TextContent,
    ThinkingContent,
    ToolResultMessage,
)
from .tool_execution import (
    AfterToolCall,
    BeforeToolCall,
    ToolBatch,
    execute_tool_calls,
    fail_tool_calls_from_truncated_message,
)
from .tools.registry import Tool, ToolContext

AgentEventSink = Callable[[AgentEvent], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class AgentContext:
    messages: list[Message] = field(default_factory=list)
    tools: list[Tool] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class PrepareRequestContext:
    context: AgentContext
    options: StreamOptions


@dataclass(frozen=True, slots=True)
class RequestOverrides:
    context: AgentContext | None = None
    options: StreamOptions | None = None


@dataclass(frozen=True, slots=True)
class TurnContext:
    message: AssistantMessage
    tool_results: list[ToolResultMessage]
    context: AgentContext


@dataclass(frozen=True, slots=True)
class TurnUpdate:
    context: AgentContext | None = None
    messages: list[Message] | None = None
    options: StreamOptions | None = None


@dataclass(frozen=True, slots=True)
class TurnDecision:
    action: Literal["continue", "end"]
    context: AgentContext | None = None


TransformContext = Callable[[list[Message]], Awaitable[list[Message]]]
ConvertToLlm = Callable[[list[Message]], Awaitable[list[Message]]]
PrepareRequest = Callable[[PrepareRequestContext], Awaitable[RequestOverrides | None]]
PrepareNextTurn = Callable[[TurnContext], Awaitable[TurnUpdate | None]]
FinishTurn = Callable[[TurnContext], Awaitable[TurnDecision | None]]
GetMessages = Callable[[], Awaitable[list[Message]]]


async def default_convert_to_llm(messages: list[Message]) -> list[Message]:
    return messages


@dataclass(frozen=True, slots=True)
class AgentLoopConfig:
    stream_fn: StreamFn
    stream_options: StreamOptions = field(default_factory=StreamOptions)
    tools: list[Tool] = field(default_factory=list)
    tool_context: ToolContext = field(default_factory=ToolContext)
    convert_to_llm: ConvertToLlm = default_convert_to_llm
    transform_context: TransformContext | None = None
    prepare_request: PrepareRequest | None = None
    prepare_next_turn: PrepareNextTurn | None = None
    finish_turn: FinishTurn | None = None
    get_steering_messages: GetMessages | None = None
    get_follow_up_messages: GetMessages | None = None
    before_tool_call: BeforeToolCall | None = None
    after_tool_call: AfterToolCall | None = None
    tool_execution: Literal["sequential"] = "sequential"
    max_output_chars: int = 8000


async def run_agent_loop(
    prompts: list[Message],
    context: AgentContext,
    config: AgentLoopConfig,
    emit: AgentEventSink,
) -> list[Message]:
    """Run until no tool call, steering message, or follow-up remains."""
    new_messages = list(prompts)
    current = AgentContext(
        messages=[*context.messages, *prompts],
        tools=context.tools,
    )

    await emit(AgentStart())
    for message in prompts:
        await emit(MessageStart(message=message))
        await emit(MessageEnd(message=message))

    await _run_loop(current, new_messages, config, emit)
    return new_messages


async def _run_loop(
    initial: AgentContext,
    new_messages: list[Message],
    initial_config: AgentLoopConfig,
    emit: AgentEventSink,
) -> None:
    current = initial
    config = initial_config
    last_turn: TurnContext | None = None
    explicit_continue = False
    pending = await _take(config.get_steering_messages)

    while True:
        has_more_tool_calls = True

        while has_more_tool_calls or pending:
            prepared: list[Message] = []
            if last_turn is not None:
                if config.prepare_next_turn is not None:
                    update = await config.prepare_next_turn(last_turn)
                    if update is not None:
                        if update.context is not None:
                            current = update.context
                        if update.options is not None:
                            config = dataclasses.replace(
                                config, stream_options=update.options
                            )
                        prepared = update.messages or []
                if not pending:
                    pending = await _take(config.get_steering_messages)
            await emit(TurnStart())

            for message in [*prepared, *pending]:
                await emit(MessageStart(message=message))
                await emit(MessageEnd(message=message))
                current.messages.append(message)
                new_messages.append(message)
            pending = []

            if config.prepare_request is not None:
                overrides = await config.prepare_request(
                    PrepareRequestContext(
                        context=current, options=config.stream_options
                    )
                )
                if overrides is not None:
                    if overrides.context is not None:
                        current = overrides.context
                    if overrides.options is not None:
                        config = dataclasses.replace(
                            config, stream_options=overrides.options
                        )

            message = await _stream_assistant(current, config, emit)
            new_messages.append(message)

            if message.stop_reason in ("error", "aborted"):
                turn = TurnContext(message=message, tool_results=[], context=current)
                decision = (
                    await config.finish_turn(turn)
                    if config.finish_turn is not None
                    else None
                )
                await emit(TurnEnd(message=message, tool_results=[]))
                if (
                    decision is not None
                    and decision.action == "continue"
                    and message.stop_reason == "error"
                ):
                    if decision.context is not None:
                        current = decision.context
                    last_turn = None
                    has_more_tool_calls = True
                    pending = await _take(config.get_steering_messages)
                    continue
                await emit(AgentEnd(messages=new_messages))
                return

            tool_calls = message.tool_calls
            tool_results: list[ToolResultMessage] = []
            has_more_tool_calls = False

            if tool_calls:
                batch: ToolBatch
                if message.stop_reason == "length":
                    batch = await fail_tool_calls_from_truncated_message(
                        tool_calls, emit=emit
                    )
                else:
                    batch = await execute_tool_calls(
                        current,
                        message,
                        before_tool_call=config.before_tool_call,
                        after_tool_call=config.after_tool_call,
                        max_output_chars=config.max_output_chars,
                        tool_context=config.tool_context,
                        emit=emit,
                    )
                tool_results = batch.messages
                has_more_tool_calls = True
                for result in tool_results:
                    current.messages.append(result)
                    new_messages.append(result)

            turn = TurnContext(
                message=message,
                tool_results=tool_results,
                context=current,
            )
            decision = (
                await config.finish_turn(turn)
                if config.finish_turn is not None
                else None
            )
            await emit(TurnEnd(message=message, tool_results=tool_results))

            if decision is not None and decision.action == "end":
                await emit(AgentEnd(messages=new_messages))
                return
            if decision is not None and decision.context is not None:
                current = decision.context

            explicit_continue = (
                decision is not None and decision.action == "continue"
            )
            pending = await _take(config.get_steering_messages)
            if has_more_tool_calls or pending:
                explicit_continue = False
            last_turn = turn

        follow_ups = await _take(config.get_follow_up_messages)
        if follow_ups:
            explicit_continue = False
            pending = follow_ups
            continue

        if explicit_continue:
            explicit_continue = False
            continue

        break

    await emit(AgentEnd(messages=new_messages))


async def _stream_assistant(
    context: AgentContext,
    config: AgentLoopConfig,
    emit: AgentEventSink,
) -> AssistantMessage:
    messages = context.messages
    if config.transform_context is not None:
        messages = await config.transform_context(messages)
    llm_messages = await config.convert_to_llm(messages)

    request = StreamRequest(
        messages=llm_messages,
        tools=[tool.spec() for tool in context.tools],
        options=config.stream_options,
    )
    model = config.stream_options.model or config.stream_fn.model

    text: list[str] = []
    thinking: list[str] = []
    await emit(MessageStart(message=AssistantMessage(model=model)))

    async def on_delta(delta: Delta) -> None:
        if delta.kind == "text":
            text.append(delta.text)
        else:
            thinking.append(delta.text)
        await emit(
            MessageUpdate(
                message=_partial(model, thinking, text),
                delta=delta,
            )
        )

    try:
        result = await config.stream_fn(request, on_delta=on_delta)
    except asyncio.CancelledError:
        aborted = _partial(model, thinking, text)
        aborted = aborted.model_copy(update={"stop_reason": "aborted"})
        context.messages.append(aborted)
        await emit(MessageEnd(message=aborted))
        raise

    context.messages.append(result)
    await emit(MessageEnd(message=result))
    return result


def _partial(model: str, thinking: list[str], text: list[str]) -> AssistantMessage:
    content: list[AssistantContent] = []
    if thinking:
        content.append(ThinkingContent(thinking="".join(thinking)))
    if text:
        content.append(TextContent(text="".join(text)))
    return AssistantMessage(content=content, model=model, stop_reason="stop")


async def _take(provider: GetMessages | None) -> list[Message]:
    if provider is None:
        return []
    return await provider()


__all__ = [
    "AgentContext",
    "AgentEventSink",
    "AgentLoopConfig",
    "FinishTurn",
    "GetMessages",
    "PrepareNextTurn",
    "PrepareRequest",
    "PrepareRequestContext",
    "RequestOverrides",
    "TransformContext",
    "TurnContext",
    "TurnDecision",
    "TurnUpdate",
    "run_agent_loop",
]
