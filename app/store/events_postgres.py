from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from psycopg import AsyncConnection, sql
from psycopg.types.json import Jsonb

from app.store.db import Database

from .events import (
    InvalidEvent,
    RunEvent,
    RunState,
    RunStatus,
    validate_payload,
)

logger = logging.getLogger(__name__)

_TERMINAL_STATUS: dict[str, RunStatus] = {
    "run_finished": "completed",
    "run_failed": "failed",
    "run_cancelled": "cancelled",
}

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

_SELECT_RUNNING = f"""
select {RUN_COLUMNS} from run
where status = 'running'
order by started_at, id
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


async def insert_events(conn: AsyncConnection, events: Sequence[RunEvent]) -> int:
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


async def select_running(conn: AsyncConnection) -> list[RunState]:
    cursor = await conn.execute(_SELECT_RUNNING)
    return [to_run(row) for row in await cursor.fetchall()]


async def select_run(
    conn: AsyncConnection,
    run_id: str,
    *,
    after_seq: int = 0,
    limit: int | None = None,
) -> list[RunEvent]:
    cursor = await conn.execute(_SELECT_RUN, (run_id, after_seq, limit))
    return [to_event(row) for row in await cursor.fetchall()]


async def select_session(
    conn: AsyncConnection,
    session_id: str,
    *,
    after_ord: int = 0,
    limit: int | None = None,
) -> list[RunEvent]:
    cursor = await conn.execute(_SELECT_SESSION, (session_id, after_ord, limit))
    return [to_event(row) for row in await cursor.fetchall()]


def to_row(event: RunEvent) -> tuple[Any, ...]:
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


def to_event(row: dict[str, Any]) -> RunEvent:
    payload = validate_payload(row["type"], dict(row["payload"]))
    return RunEvent(
        id=row["id"],
        session_id=row["session_id"],
        run_id=row["run_id"],
        seq=row["seq"],
        type=row["type"],
        payload=payload,
        timestamp=row["created_at"],
        ord=row["ord"],
    )


class PostgresEventStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def append(self, events: Sequence[RunEvent]) -> None:
        batch = _normalize(events)
        if not batch:
            return
        async with self._db.transaction() as tx:
            inserted = await insert_events(tx, batch)
            await upsert_runs(tx, _summarize(batch))
        skipped = len(batch) - inserted
        if skipped:
            logger.warning(
                "event store skipped %d of %d events already present by id",
                skipped,
                len(batch),
            )

    async def read_run(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        limit: int | None = None,
    ) -> list[RunEvent]:
        async with self._db.transaction(readonly=True) as tx:
            return await select_run(tx, run_id, after_seq=after_seq, limit=limit)

    async def read_session(
        self,
        session_id: str,
        *,
        after_ord: int = 0,
        limit: int | None = None,
    ) -> list[RunEvent]:
        async with self._db.transaction(readonly=True) as tx:
            return await select_session(
                tx, session_id, after_ord=after_ord, limit=limit
            )

    async def read_run_state(self, run_id: str) -> RunState | None:
        async with self._db.transaction(readonly=True) as tx:
            return await select_run_state(tx, run_id)

    async def list_runs(
        self,
        session_id: str,
        *,
        status: RunStatus | None = None,
        limit: int = 50,
    ) -> list[RunState]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        async with self._db.transaction(readonly=True) as tx:
            return await select_runs(tx, session_id, status=status, limit=limit)

    async def list_running(self) -> list[RunState]:
        async with self._db.transaction(readonly=True) as tx:
            return await select_running(tx)


def _normalize(events: Sequence[RunEvent]) -> list[RunEvent]:
    batch: list[RunEvent] = []
    ids: set[str] = set()
    sequences: set[tuple[str, str, int]] = set()
    sessions: dict[str, str] = {}
    for event in events:
        if not isinstance(event, RunEvent):
            raise InvalidEvent(f"not an event: {event!r}")
        if not event.session_id or not event.run_id:
            raise InvalidEvent("event must carry a session_id and a run_id")
        if event.seq <= 0:
            raise InvalidEvent(f"event seq must be positive, got {event.seq}")
        if event.id in ids:
            raise InvalidEvent(f"duplicate event id in one batch: {event.id}")
        ids.add(event.id)
        if (event.run_id, event.session_id, event.seq) in sequences:
            raise InvalidEvent(f"duplicate seq {event.seq} for run {event.run_id}")
        sequences.add((event.run_id, event.session_id, event.seq))
        owner = sessions.setdefault(event.run_id, event.session_id)
        if owner != event.session_id:
            raise InvalidEvent(
                f"run {event.run_id} appears in sessions {owner} and {event.session_id}"
            )
        batch.append(
            replace(event, payload=validate_payload(event.type, event.payload))
        )

    order: list[str] = []
    grouped: dict[str, list[RunEvent]] = {}
    for event in batch:
        if event.run_id not in grouped:
            order.append(event.run_id)
        grouped.setdefault(event.run_id, []).append(event)

    ordered: list[RunEvent] = []
    for run_id in order:
        ordered.extend(sorted(grouped[run_id], key=lambda event: event.seq))
    return ordered


def _summarize(batch: list[RunEvent]) -> list[RunState]:
    grouped: dict[str, list[RunEvent]] = {}
    for event in batch:
        grouped.setdefault(event.run_id, []).append(event)

    runs: list[RunState] = []
    for run_id, items in grouped.items():
        first, last = items[0], items[-1]
        status = _TERMINAL_STATUS.get(last.type, "running")
        runs.append(
            RunState(
                id=run_id,
                session_id=last.session_id,
                status=status,
                last_seq=last.seq,
                started_at=first.timestamp,
                updated_at=last.timestamp,
                finished_at=last.timestamp if status != "running" else None,
                stop_reason=(
                    last.payload.get("stop_reason") if status != "running" else None
                ),
                error_message=(
                    last.payload.get("error_message") if status == "failed" else None
                ),
            )
        )
    return runs


__all__ = ["PostgresEventStore"]
