"""The trace in Postgres: the rows, and what a second write of one id does.

`test_event_sink.py` covers when a batch is written. This covers what lands.
"""

from __future__ import annotations

import asyncio

from app.infra.events import Event
from app.infra.events.postgres import PostgresEventStore
from tests.pg import postgres


def event(kind: str = "run_started", seq: int = 1) -> Event:
    return Event(type=kind, session_id="s1", run_id="r1", seq=seq, payload={"step": 2})


def test_written_events_come_back_in_order() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresEventStore(database)
            await store.append([event(seq=1), event("turn_end", seq=2)])

            stored = await store.read_run("r1")

            assert [e.seq for e in stored] == [1, 2]
            assert [e.type for e in stored] == ["run_started", "turn_end"]
            assert stored[1].payload == {"step": 2}

    asyncio.run(scenario())


def test_the_same_event_is_stored_once() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresEventStore(database)
            one = event()

            # The id is chosen before the row exists, so a write that is
            # retried after a timeout must not duplicate it.
            await store.append([one])
            await store.append([one])

            assert len(await store.read_session("s1")) == 1

    asyncio.run(scenario())
