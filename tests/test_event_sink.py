"""The event log: batched on the way in, readable on the way out."""

from __future__ import annotations

import asyncio

from app.infra.db import Database
from app.infra.events import Event, EventBus, mapper
from app.infra.events.postgres import PostgresEventSink
from tests.pg import postgres


def event(kind: str = "turn_start", seq: int = 1) -> Event:
    return Event(type=kind, session_id="s1", run_id="r1", seq=seq, payload={"step": 1})


async def trace(database: Database, session_id: str = "s1") -> list[Event]:
    """What a reader gets back: the rows, mapped to events."""
    async with database.connection() as connection:
        return await mapper.select_session(connection, session_id)


def test_events_wait_in_the_buffer_until_flushed() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            bus = EventBus()
            sink = PostgresEventSink(database, batch_size=10, flush_interval_s=30)
            sink.attach(bus)
            run = bus.start_run("s1")

            await run.emit("run_started", agent="tester", request={"model": "test"})
            await run.emit("message_delta", kind="thinking", delta="想一想")
            await run.emit("tool_finished", tool_name="echo", content="hi")

            assert await trace(database) == []
            await sink.flush()

            stored = await trace(database)
            assert [(e.run_id, e.seq, e.type) for e in stored] == [
                (run.run_id, 1, "run_started"),
                (run.run_id, 2, "message_delta"),
                (run.run_id, 3, "tool_finished"),
            ]
            assert stored[0].payload["request"]["model"] == "test"
            assert stored[1].payload["delta"] == "想一想"

            await sink.close()

    asyncio.run(scenario())


def test_close_writes_what_is_left() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            sink = PostgresEventSink(database, batch_size=100, flush_interval_s=30)
            for seq in range(1, 6):
                sink.record(event(seq=seq))

            await sink.close()

            assert len(await trace(database)) == 5
            assert sink.dropped == 0

    asyncio.run(scenario())


def test_the_same_event_is_stored_once() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            sink = PostgresEventSink(database, batch_size=10, flush_interval_s=30)
            one = event()
            sink.record(one)
            sink.record(one)

            await sink.flush()
            assert len(await trace(database)) == 1

            # A write that is retried after a failure is safe too.
            sink.record(one)
            await sink.flush()
            assert len(await trace(database)) == 1

            await sink.close()

    asyncio.run(scenario())


def test_a_full_buffer_drops_the_oldest() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            # No await between records, so the background task never runs and
            # the buffer really fills up.
            sink = PostgresEventSink(
                database, batch_size=2, max_pending=2, flush_interval_s=30
            )
            for seq in range(1, 6):
                sink.record(event(seq=seq))

            assert sink.dropped == 3
            await sink.close()
            assert len(await trace(database)) == 2

    asyncio.run(scenario())


def test_skipped_types_are_never_written() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            sink = PostgresEventSink(
                database, batch_size=10, flush_interval_s=30, skip={"message_delta"}
            )
            sink.record(event("message_delta", seq=1))
            sink.record(event("message_end", seq=2))

            await sink.close()

            stored = await trace(database)
            assert [e.type for e in stored] == ["message_end"]

    asyncio.run(scenario())


def test_a_dead_database_does_not_reach_the_caller() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            sink = PostgresEventSink(database, batch_size=10, flush_interval_s=30)
            sink.record(event())
            await database.close()

            # The caller is the agent loop; a lost event must not fail a run.
            await sink.flush()
            assert sink.dropped == 1
            await sink.close()

    asyncio.run(scenario())
