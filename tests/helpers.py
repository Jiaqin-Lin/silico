"""Shared transcript fixtures for the compaction and session tests."""

from __future__ import annotations

from app.agent.config import AgentConfig
from app.agent.session import AgentSession
from app.core.clock import SYSTEM_CLOCK, Clock
from app.core.ids import DEFAULT_IDS, IdSource
from app.core.messages import AssistantMessage, TextContent, Usage, UserMessage
from app.core.tools import ToolRegistry
from app.store import SessionRecord
from app.store.session_file import FileSessionStore
from tests.fakes import (
    FakeLLM,
    assistant,
    entries,
    make_registry,
    session_for,
)

SUMMARY = "## Goal\nShip the thing."


def big(text: str) -> AssistantMessage:
    """An assistant answer whose recorded usage makes it worth 100 tokens."""
    return assistant(TextContent(text=text), usage=Usage(total_tokens=100))


async def seed(
    store: FileSessionStore,
    session_id: str | None = None,
    *,
    cwd: str = "/work",
    turns: int = 0,
    chars: int = 350,
) -> str:
    """Seed `turns` question/answer pairs, creating the session when unnamed."""
    if session_id is None:
        session_id = (await store.create(agent="test", cwd=cwd)).id
    for index in range(turns):
        await store.append(
            session_id,
            entries(
                UserMessage(content=[TextContent(text=f"question {index}")]),
                big("a" * chars),
            ),
        )
    return session_id


def loop_for(
    store: FileSessionStore,
    record: SessionRecord,
    replies: list[AssistantMessage],
    *,
    config: AgentConfig | None = None,
    tools: ToolRegistry | None = None,
    clock: Clock = SYSTEM_CLOCK,
    ids: IdSource = DEFAULT_IDS,
) -> tuple[AgentSession, FakeLLM]:
    """A session over `store` that answers with `replies` in order."""
    llm = FakeLLM(replies)
    return (
        session_for(
            store,
            record,
            llm,
            config=config,
            tools=tools or make_registry([]),
            clock=clock,
            ids=ids,
        ),
        llm,
    )
