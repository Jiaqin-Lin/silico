"""Shared transcript fixtures for the compaction and session tests."""

from __future__ import annotations

from app.agent.session import AgentSession
from app.core.messages import AssistantMessage, TextContent, Usage, UserMessage
from app.store import RunEvent
from tests.fakes import (
    FakeLLM,
    InMemorySessionStore,
    assistant,
    entries,
    make_bus,
    make_registry,
    session_over,
)

SUMMARY = "## Goal\nShip the thing."


def big(text: str) -> AssistantMessage:
    """An assistant answer whose recorded usage makes it worth 100 tokens."""
    return assistant(TextContent(text=text), usage=Usage(total_tokens=100))


async def seed(store: InMemorySessionStore, turns: int, chars: int = 350) -> None:
    """Fill session s1 with `turns` question/answer pairs."""
    await store.ensure("s1", agent="tester")
    for index in range(turns):
        await store.append(
            "s1",
            entries(UserMessage(content=f"question {index}"), big("a" * chars)),
        )


def loop_for(
    store: InMemorySessionStore,
    replies: list[AssistantMessage],
    events: list[RunEvent] | None = None,
) -> tuple[AgentSession, FakeLLM]:
    """A session over `store` that answers with `replies` in order."""
    llm = FakeLLM(replies)
    return (
        session_over(
            store,
            stream_fn=llm,
            tools=make_registry([]),
            events=make_bus(events if events is not None else []),
        ),
        llm,
    )
