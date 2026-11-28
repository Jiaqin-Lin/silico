from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from app.agent import AgentSession
from app.core.llm import StreamFn
from app.core.tools import (
    ToolRegistry,
    bash_tool,
    edit_tool,
    read_tool,
    write_tool,
)
from app.llm import LLMClient, LLMConfig
from app.settings import Settings
from app.store import BatchedEventSink, EventBus, RunEventType
from app.store.db import Database
from app.store.events_postgres import PostgresEventStore
from app.store.input_postgres import PostgresInputStore
from app.store.lease_postgres import PostgresLeaseStore
from app.store.session_postgres import PostgresSessionStore

__all__ = ["Runtime", "build_runtime"]


@dataclass(slots=True)
class Runtime:
    database: Database
    store: PostgresSessionStore
    leases: PostgresLeaseStore
    inputs: PostgresInputStore
    events: EventBus
    sink: BatchedEventSink
    session: AgentSession

    async def close(self) -> None:
        await self.sink.close()
        await self.database.close()


async def build_runtime(
    *,
    database_url: str | None = None,
    llm: StreamFn | None = None,
    tools: ToolRegistry | None = None,
    event_flush_interval_s: float = 0.5,
    event_skip: Collection[RunEventType] = ("message_delta",),
) -> Runtime:
    settings = Settings.from_env()

    selected_tools = tools or ToolRegistry()
    for builtin in (read_tool, write_tool, edit_tool, bash_tool):
        if builtin.name not in selected_tools.names():
            selected_tools.register(builtin)
    selected_llm = llm or LLMClient(LLMConfig.from_settings(settings))

    database = await Database.open(database_url or settings.require_database_url())
    store = PostgresSessionStore(database)
    leases = PostgresLeaseStore(database)
    inputs = PostgresInputStore(database)
    events = EventBus()
    sink = BatchedEventSink(
        PostgresEventStore(database),
        flush_interval_s=event_flush_interval_s,
        skip=event_skip,
    )
    sink.attach(events)
    session = AgentSession(
        store=store,
        leases=leases,
        inputs=inputs,
        stream_fn=selected_llm,
        tools=selected_tools,
        events=events,
        skills_root=(
            Path(settings.skills_dir) if settings.skills_dir is not None else None
        ),
    )

    return Runtime(
        database=database,
        store=store,
        leases=leases,
        inputs=inputs,
        events=events,
        sink=sink,
        session=session,
    )
