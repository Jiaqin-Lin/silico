"""One run of the turn loop, with events fanning out to subscribers.

`Agent` holds no conversation state: the loop keeps the transcript for the
duration of a run and reports it through `AgentEnd`. Continuation comes from
the caller through `prepare_request`, so an `Agent` can be created per run.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from .agent_loop import (
    AgentContext,
    AgentLoopConfig,
    ConvertToLlm,
    FinishTurn,
    GetMessages,
    GetRequestOptions,
    PrepareNextTurn,
    PrepareRequest,
    TransformContext,
    default_convert_to_llm,
    default_request_options,
    run_agent_loop,
)
from .clock import SYSTEM_CLOCK, Clock
from .events import AgentEvent
from .llm import StreamFn
from .messages import Message, TextContent, UserMessage
from .tool_execution import AfterToolCall, BeforeToolCall
from .tools.registry import Tool, ToolContext

AgentEventListener = Callable[[AgentEvent], Awaitable[None] | None]


@dataclass(frozen=True, slots=True)
class AgentOptions:
    stream_fn: StreamFn
    get_request_options: GetRequestOptions = default_request_options
    clock: Clock = SYSTEM_CLOCK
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


class Agent:
    def __init__(self, options: AgentOptions) -> None:
        self._options = options
        self._listeners: list[AgentEventListener] = []

    def subscribe(self, listener: AgentEventListener) -> Callable[[], None]:
        """Add a listener; every event is awaited before the next one is emitted."""
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    async def prompt(self, message: str | Message | list[Message]) -> None:
        """Run until the agent would stop and no follow-up remains."""
        prompts = _normalize(message, self._options.clock)
        await run_agent_loop(
            prompts,
            AgentContext(messages=[], tools=list(self._options.tools)),
            self._loop_config(),
            self._process,
        )

    def _loop_config(self) -> AgentLoopConfig:
        options = self._options
        return AgentLoopConfig(
            stream_fn=options.stream_fn,
            get_request_options=options.get_request_options,
            tools=options.tools,
            tool_context=options.tool_context,
            convert_to_llm=options.convert_to_llm,
            transform_context=options.transform_context,
            prepare_request=options.prepare_request,
            prepare_next_turn=options.prepare_next_turn,
            finish_turn=options.finish_turn,
            get_steering_messages=options.get_steering_messages,
            get_follow_up_messages=options.get_follow_up_messages,
            before_tool_call=options.before_tool_call,
            after_tool_call=options.after_tool_call,
        )

    async def _process(self, event: AgentEvent) -> None:
        for listener in list(self._listeners):
            result = listener(event)
            if asyncio.iscoroutine(result):
                await result


def _normalize(message: str | Message | list[Message], clock: Clock) -> list[Message]:
    if isinstance(message, str):
        return [UserMessage(content=[TextContent(text=message)], timestamp=clock.now())]
    if isinstance(message, list):
        return list(message)
    return [message]


__all__ = [
    "Agent",
    "AgentEventListener",
    "AgentOptions",
]
