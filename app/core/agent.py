"""One run of the turn loop, with events fanning out to subscribers.

`Agent` holds no conversation state: the loop keeps the transcript for the
duration of a run and reports it through `AgentEnd`. Continuation comes from
the caller through `prepare_request`, so an `Agent` can be created per run.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from .agent_loop import AgentContext, AgentLoopConfig, run_agent_loop
from .clock import SYSTEM_CLOCK, Clock
from .events import AgentEvent
from .messages import Message, TextContent, UserMessage
from .tools.registry import Tool

AgentEventListener = Callable[[AgentEvent], Awaitable[None] | None]


@dataclass(frozen=True, slots=True)
class AgentOptions(AgentLoopConfig):
    """The loop's hooks plus what the first turn needs: a clock and tools."""

    clock: Clock = SYSTEM_CLOCK
    tools: list[Tool] = field(default_factory=list)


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
            self._options,
            self._process,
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
