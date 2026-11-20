"""Build the app's object graph in one place.

Everything below `app` takes its collaborators as arguments. This module is the
only place that knows which implementation of each one to construct, so adding
a web UI or a worker does not mean copying the wiring.

`Runtime.close()` is the matching teardown: flush the event log first, because
the sink writes in the background, then close the pool.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass

from app.agent import AgentLoop, Conversation
from app.config import Settings
from app.core.llm import LLM
from app.infra.db import Database
from app.infra.events import BatchedEventSink, EventBus, EventType
from app.infra.events.postgres import PostgresEventStore
from app.infra.llm import LLMClient, LLMConfig
from app.infra.session.postgres import PostgresSessionStore
from app.infra.tools import ToolRegistry

__all__ = ["Runtime", "build_runtime"]


@dataclass(slots=True)
class Runtime:
    database: Database
    store: PostgresSessionStore
    events: EventBus
    sink: BatchedEventSink
    conversation: Conversation

    async def close(self) -> None:
        await self.sink.close()
        await self.database.close()


async def build_runtime(
    *,
    database_url: str | None = None,
    llm: LLM | None = None,
    tools: ToolRegistry | None = None,
    event_flush_interval_s: float = 0.5,
    event_skip: Collection[EventType] = ("message_delta",),
) -> Runtime:
    settings = Settings.from_env()

    selected_tools = tools or ToolRegistry()
    selected_llm = llm or LLMClient(LLMConfig.from_settings(settings))

    database = await Database.open(database_url or settings.require_database_url())
    store = PostgresSessionStore(database)
    events = EventBus()
    sink = BatchedEventSink(
        PostgresEventStore(database),
        flush_interval_s=event_flush_interval_s,
        skip=event_skip,
    )
    sink.attach(events)
    loop = AgentLoop(llm=selected_llm, tools=selected_tools, events=events, store=store)

    return Runtime(
        database=database,
        store=store,
        events=events,
        sink=sink,
        conversation=Conversation(loop=loop, store=store),
    )
