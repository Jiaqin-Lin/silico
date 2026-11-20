"""Doubles the agent tests share: a scripted model, two tools, a profile."""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import BaseModel

from app.agent.profile import AgentProfile
from app.core.messages import (
    AssistantMessage,
    Delta,
    ModelError,
    TextContent,
    ThinkingContent,
    ToolCallContent,
    Usage,
)
from app.infra.events import Event, EventBus
from app.infra.tools import ToolContext, ToolRegistry, tool


def make_registry(recorder: list[dict[str, Any]]) -> ToolRegistry:
    class EchoArgs(BaseModel):
        text: str

    @tool(EchoArgs, name="echo", description="Echo text", timeout_s=5.0)
    def echo(args: EchoArgs, ctx: ToolContext) -> str:
        recorder.append({"tool": "echo", "text": args.text})
        return f"echo: {args.text}"

    class OtherArgs(BaseModel):
        text: str = ""

    @tool(OtherArgs, name="other", description="Another tool", timeout_s=5.0)
    def other(args: OtherArgs, ctx: ToolContext) -> str:
        recorder.append({"tool": "other", "text": args.text})
        return "other"

    return ToolRegistry([echo, other])


def make_profile(
    *, tools: tuple[str, ...] = ("echo",), max_steps: int = 4
) -> AgentProfile:
    return AgentProfile(
        name="test",
        system_prompt="You are a test agent.",
        tools=list(tools),
        max_steps=max_steps,
    )


def make_bus(events: list[Event]) -> EventBus:
    bus = EventBus()

    async def record(event: Event) -> None:
        events.append(event)

    bus.subscribe("*", record)
    return bus


class FakeLLM:
    """Answers with the replies it was given, in order, and keeps the requests."""

    model = "fake-model"

    def __init__(self, replies: list[AssistantMessage]) -> None:
        self._replies = list(replies)
        self.requests: list[dict[str, Any]] = []

    async def complete(
        self,
        messages: list[Any],
        tools: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> AssistantMessage:
        self.requests.append({"messages": list(messages), "tools": tools, **kwargs})
        if not self._replies:
            raise AssertionError("FakeLLM ran out of replies")
        return self._replies.pop(0)


class StreamingFakeLLM(FakeLLM):
    """Reports deltas the way the real client does, before returning."""

    def __init__(self, replies: list[AssistantMessage], deltas: list[Delta]) -> None:
        super().__init__(replies)
        self._deltas = deltas

    async def complete(self, messages, tools=None, **kwargs):  # type: ignore[no-untyped-def]
        on_delta = kwargs.get("on_delta")
        for delta in self._deltas:
            result = on_delta(delta)
            if asyncio.iscoroutine(result):
                await result
        return await super().complete(messages, tools, **kwargs)


def assistant(
    *content: TextContent | ThinkingContent | ToolCallContent,
    stop_reason: str = "stop",
    usage: Usage | None = None,
    error_message: str | None = None,
    error: ModelError | None = None,
) -> AssistantMessage:
    return AssistantMessage(
        content=list(content),
        model="fake",
        stop_reason=stop_reason,
        usage=usage or Usage(),
        error_message=error_message,
        error=error,
    )
