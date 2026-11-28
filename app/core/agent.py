"""Stateful wrapper around the turn loop.

`Agent` owns the transcript and the streaming state, fans events out to
subscribers, and exposes prompt/abort/wait. It knows nothing about sessions,
stores, or the audit trace.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from .agent_loop import (
    AgentContext,
    AgentLoopConfig,
    ConvertToLlm,
    FinishTurn,
    GetMessages,
    PrepareNextTurn,
    PrepareRequest,
    TransformContext,
    default_convert_to_llm,
    run_agent_loop,
)
from .clock import SYSTEM_CLOCK, Clock
from .events import (
    AgentEnd,
    AgentEvent,
    MessageEnd,
    MessageStart,
    MessageUpdate,
    ToolExecutionEnd,
    ToolExecutionStart,
    TurnEnd,
)
from .llm import StreamFn, StreamOptions
from .messages import AssistantMessage, Message, UserMessage
from .tool_execution import AfterToolCall, BeforeToolCall
from .tools.registry import Tool, ToolContext

AgentEventListener = Callable[[AgentEvent], Awaitable[None] | None]


@dataclass(slots=True)
class AgentState:
    messages: list[Message] = field(default_factory=list)
    tools: list[Tool] = field(default_factory=list)
    is_streaming: bool = False
    streaming_message: Message | None = None
    pending_tool_calls: set[str] = field(default_factory=set)
    error_message: str | None = None


@dataclass(frozen=True, slots=True)
class AgentOptions:
    stream_fn: StreamFn
    clock: Clock = SYSTEM_CLOCK
    messages: list[Message] = field(default_factory=list)
    tools: list[Tool] = field(default_factory=list)
    stream_options: StreamOptions = field(default_factory=StreamOptions)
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


class Agent:
    def __init__(self, options: AgentOptions) -> None:
        self._options = options
        self._state = AgentState(
            messages=list(options.messages),
            tools=list(options.tools),
        )
        self._listeners: list[AgentEventListener] = []
        self._task: asyncio.Task[None] | None = None

    @property
    def state(self) -> AgentState:
        return self._state

    def subscribe(self, listener: AgentEventListener) -> Callable[[], None]:
        """Add a listener; every event is awaited before the next one is emitted."""
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    async def prompt(self, message: str | Message | list[Message]) -> None:
        """Run until the agent would stop and no follow-up remains."""
        if self._task is not None:
            raise RuntimeError(
                "agent is already running; use a queue or wait for completion"
            )
        prompts = _normalize(message, self._options.clock)
        self._state.is_streaming = True
        self._state.streaming_message = None
        self._state.error_message = None
        self._task = asyncio.current_task()
        try:
            await run_agent_loop(
                prompts,
                AgentContext(
                    messages=list(self._state.messages),
                    tools=list(self._state.tools),
                ),
                self._loop_config(),
                self._process,
            )
        finally:
            self._state.is_streaming = False
            self._state.streaming_message = None
            self._state.pending_tool_calls = set()
            self._task = None

    def abort(self) -> None:
        """Cancel the current run; the loop keeps the partial answer."""
        if self._task is not None:
            self._task.cancel()

    async def wait_for_idle(self) -> None:
        task = self._task
        if task is not None and task is not asyncio.current_task():
            await asyncio.gather(task, return_exceptions=True)

    def _loop_config(self) -> AgentLoopConfig:
        options = self._options
        return AgentLoopConfig(
            stream_fn=options.stream_fn,
            stream_options=options.stream_options,
            tools=self._state.tools,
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
            tool_execution=options.tool_execution,
            max_output_chars=options.max_output_chars,
        )

    async def _process(self, event: AgentEvent) -> None:
        self._reduce(event)
        for listener in list(self._listeners):
            result = listener(event)
            if asyncio.iscoroutine(result):
                await result

    def _reduce(self, event: AgentEvent) -> None:
        if isinstance(event, (MessageStart, MessageUpdate)):
            self._state.streaming_message = event.message
        elif isinstance(event, MessageEnd):
            self._state.streaming_message = None
            self._state.messages.append(event.message)
        elif isinstance(event, ToolExecutionStart):
            self._state.pending_tool_calls.add(event.tool_call_id)
        elif isinstance(event, ToolExecutionEnd):
            self._state.pending_tool_calls.discard(event.tool_call_id)
        elif isinstance(event, TurnEnd):
            if (
                isinstance(event.message, AssistantMessage)
                and event.message.error_message
            ):
                self._state.error_message = event.message.error_message
        elif isinstance(event, AgentEnd):
            self._state.streaming_message = None


def _normalize(message: str | Message | list[Message], clock: Clock) -> list[Message]:
    if isinstance(message, str):
        return [UserMessage(content=message, timestamp=clock.now())]
    if isinstance(message, list):
        return list(message)
    return [message]


__all__ = [
    "Agent",
    "AgentEventListener",
    "AgentOptions",
    "AgentState",
]
