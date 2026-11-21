from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from psycopg import AsyncConnection, sql
from psycopg.types.json import Jsonb

from .payloads import validate_payload
from .types import Event, RunState

COLUMNS = "id, session_id, run_id, seq, type, payload, created_at, ord"
_INSERT_COLUMNS = (
    "id",
    "session_id",
    "run_id",
    "seq",
    "type",
    "payload",
    "created_at",
)

_CHUNK_SIZE = 500

_SELECT_RUN = f"""
select {COLUMNS} from run_event
where run_id = %s and seq > %s
order by seq
limit %s
"""

_SELECT_SESSION = f"""
select {COLUMNS} from run_event
where session_id = %s and ord > %s
order by ord
limit %s
"""

RUN_COLUMNS = (
    "id, session_id, status, last_seq, started_at, updated_at, "
    "finished_at, stop_reason, error_message"
)

_UPSERT_RUN_TAIL = """
on conflict (id) do update set
    last_seq = greatest(run.last_seq, excluded.last_seq),
    status = case when excluded.last_seq >= run.last_seq
                  then excluded.status else run.status end,
    finished_at = case when excluded.last_seq >= run.last_seq
                       then excluded.finished_at else run.finished_at end,
    stop_reason = case when excluded.last_seq >= run.last_seq
                       then excluded.stop_reason else run.stop_reason end,
    error_message = case when excluded.last_seq >= run.last_seq
                         then excluded.error_message else run.error_message end,
    updated_at = now()
"""

_SELECT_RUN_STATE = f"select {RUN_COLUMNS} from run where id = %s"

_SELECT_RUNS = f"""
select {RUN_COLUMNS} from run
where session_id = %s {{filter}}
order by started_at desc, id
limit %s
"""


def _insert_statement(count: int) -> sql.SQL:
    row = sql.SQL("(" + ", ".join(["%s"] * len(_INSERT_COLUMNS)) + ")")
    return sql.SQL(
        "insert into run_event ({columns}) values {values} "
        "on conflict (id) do nothing returning id"
    ).format(
        columns=sql.SQL(", ").join(map(sql.Identifier, _INSERT_COLUMNS)),
        values=sql.SQL(", ").join([row] * count),
    )


async def insert_events(conn: AsyncConnection, events: Sequence[Event]) -> int:
    inserted = 0
    for start in range(0, len(events), _CHUNK_SIZE):
        chunk = events[start : start + _CHUNK_SIZE]
        params = [value for event in chunk for value in to_row(event)]
        cursor = await conn.execute(_insert_statement(len(chunk)), params)
        inserted += len(await cursor.fetchall())
    return inserted


def _upsert_runs_statement(count: int) -> sql.SQL:
    row = sql.SQL("(%s, %s, %s, %s, %s, now(), %s, %s, %s)")
    return sql.SQL(
        "insert into run (id, session_id, status, last_seq, started_at, "
        "updated_at, finished_at, stop_reason, error_message) "
        "values {values} {tail}"
    ).format(
        values=sql.SQL(", ").join([row] * count),
        tail=sql.SQL(_UPSERT_RUN_TAIL),
    )


async def upsert_runs(conn: AsyncConnection, runs: Sequence[RunState]) -> None:
    if not runs:
        return
    params = [
        value
        for run in runs
        for value in (
            run.id,
            run.session_id,
            run.status,
            run.last_seq,
            run.started_at,
            run.finished_at,
            run.stop_reason,
            run.error_message,
        )
    ]
    await conn.execute(_upsert_runs_statement(len(runs)), params)


async def select_run_state(conn: AsyncConnection, run_id: str) -> RunState | None:
    cursor = await conn.execute(_SELECT_RUN_STATE, (run_id,))
    row = await cursor.fetchone()
    return to_run(row) if row is not None else None


async def select_runs(
    conn: AsyncConnection,
    session_id: str,
    *,
    status: str | None = None,
    limit: int = 50,
) -> list[RunState]:
    if status is None:
        query = sql.SQL(_SELECT_RUNS.format(filter=""))
        params = (session_id, limit)
    else:
        query = sql.SQL(_SELECT_RUNS.format(filter="and status = %s"))
        params = (session_id, status, limit)
    cursor = await conn.execute(query, params)
    return [to_run(row) for row in await cursor.fetchall()]


async def select_run(
    conn: AsyncConnection,
    run_id: str,
    *,
    after_seq: int = 0,
    limit: int | None = None,
) -> list[Event]:
    cursor = await conn.execute(_SELECT_RUN, (run_id, after_seq, limit))
    return [to_event(row) for row in await cursor.fetchall()]


async def select_session(
    conn: AsyncConnection,
    session_id: str,
    *,
    after_ord: int = 0,
    limit: int | None = None,
) -> list[Event]:
    cursor = await conn.execute(_SELECT_SESSION, (session_id, after_ord, limit))
    return [to_event(row) for row in await cursor.fetchall()]


def to_row(event: Event) -> tuple[Any, ...]:
    return (
        event.id,
        event.session_id,
        event.run_id,
        event.seq,
        event.type,
        Jsonb(event.payload),
        event.timestamp,
    )


def to_run(row: dict[str, Any]) -> RunState:
    return RunState(
        id=row["id"],
        session_id=row["session_id"],
        status=row["status"],
        last_seq=row["last_seq"],
        started_at=row["started_at"],
        updated_at=row["updated_at"],
        finished_at=row["finished_at"],
        stop_reason=row["stop_reason"],
        error_message=row["error_message"],
    )


def to_event(row: dict[str, Any]) -> Event:
    payload = validate_payload(row["type"], dict(row["payload"]))
    return Event(
        id=row["id"],
        session_id=row["session_id"],
        run_id=row["run_id"],
        seq=row["seq"],
        type=row["type"],
        payload=payload,
        timestamp=row["created_at"],
        ord=row["ord"],
    )
