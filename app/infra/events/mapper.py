"""Every statement against `run_event`, and the row shape around it.

The trace is written in batches while a run happens and read afterwards. Both
directions of the mapping live here so the column list, the JSON encoding, and
the `Event` fields stay in one place: a reader no longer has to know that the
table calls an event's body `payload`.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from .types import Event

COLUMNS = "id, session_id, run_id, seq, type, payload, created_at"

_INSERT = f"""
insert into run_event ({COLUMNS})
values (%s, %s, %s, %s, %s, %s, %s)
on conflict (id) do nothing
"""

_SELECT_RUN = f"""
select {COLUMNS} from run_event where run_id = %s order by seq
"""

_SELECT_SESSION = f"""
select {COLUMNS} from run_event
where session_id = %s
order by created_at, seq
"""


def _dumps(value: object) -> str:
    # Event bodies are written by the loop, so a value that json does not know
    # (a datetime, a UUID) becomes its string form instead of failing the run.
    return json.dumps(value, ensure_ascii=False, default=str)


async def insert_events(conn: AsyncConnection, events: Sequence[Event]) -> None:
    """Many rows in one round trip. The caller owns the transaction."""
    if not events:
        return
    async with conn.cursor() as cursor:
        await cursor.executemany(_INSERT, [to_row(event) for event in events])


async def select_run(conn: AsyncConnection, run_id: str) -> list[Event]:
    """One run's events, in the order the loop emitted them."""
    cursor = await conn.execute(_SELECT_RUN, (run_id,))
    return [to_event(row) for row in await cursor.fetchall()]


async def select_session(conn: AsyncConnection, session_id: str) -> list[Event]:
    """Every run in the session, interleaved the way they were written."""
    cursor = await conn.execute(_SELECT_SESSION, (session_id,))
    return [to_event(row) for row in await cursor.fetchall()]


def to_row(event: Event) -> tuple[Any, ...]:
    return (
        event.id,
        event.session_id,
        event.run_id,
        event.seq,
        event.type,
        Jsonb(event.payload, dumps=_dumps),
        event.timestamp,
    )


def to_event(row: dict[str, Any]) -> Event:
    return Event(
        id=row["id"],
        session_id=row["session_id"],
        run_id=row["run_id"],
        seq=row["seq"],
        type=row["type"],
        payload=dict(row["payload"]),
        timestamp=row["created_at"],
    )
