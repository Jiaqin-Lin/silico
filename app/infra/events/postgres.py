from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import replace

from app.infra.db import Database

from . import mapper
from .payloads import validate_payload
from .types import Event, InvalidEvent, RunState, RunStatus

logger = logging.getLogger(__name__)

_TERMINAL_STATUS: dict[str, RunStatus] = {
    "run_finished": "completed",
    "run_failed": "failed",
    "run_cancelled": "cancelled",
}


class PostgresEventStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def append(self, events: Sequence[Event]) -> None:
        batch = _normalize(events)
        if not batch:
            return
        async with self._db.transaction() as tx:
            inserted = await mapper.insert_events(tx, batch)
            await mapper.upsert_runs(tx, _summarize(batch))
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
    ) -> list[Event]:
        async with self._db.transaction(readonly=True) as tx:
            return await mapper.select_run(
                tx, run_id, after_seq=after_seq, limit=limit
            )

    async def read_session(
        self,
        session_id: str,
        *,
        after_ord: int = 0,
        limit: int | None = None,
    ) -> list[Event]:
        async with self._db.transaction(readonly=True) as tx:
            return await mapper.select_session(
                tx, session_id, after_ord=after_ord, limit=limit
            )

    async def read_run_state(self, run_id: str) -> RunState | None:
        async with self._db.transaction(readonly=True) as tx:
            return await mapper.select_run_state(tx, run_id)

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
            return await mapper.select_runs(
                tx, session_id, status=status, limit=limit
            )


def _normalize(events: Sequence[Event]) -> list[Event]:
    batch: list[Event] = []
    ids: set[str] = set()
    sequences: set[tuple[str, str, int]] = set()
    sessions: dict[str, str] = {}
    for event in events:
        if not isinstance(event, Event):
            raise InvalidEvent(f"not an event: {event!r}")
        if not event.session_id or not event.run_id:
            raise InvalidEvent("event must carry a session_id and a run_id")
        if event.seq <= 0:
            raise InvalidEvent(f"event seq must be positive, got {event.seq}")
        if event.id in ids:
            raise InvalidEvent(f"duplicate event id in one batch: {event.id}")
        ids.add(event.id)
        if (event.run_id, event.session_id, event.seq) in sequences:
            raise InvalidEvent(
                f"duplicate seq {event.seq} for run {event.run_id}"
            )
        sequences.add((event.run_id, event.session_id, event.seq))
        owner = sessions.setdefault(event.run_id, event.session_id)
        if owner != event.session_id:
            raise InvalidEvent(
                f"run {event.run_id} appears in sessions {owner} and "
                f"{event.session_id}"
            )
        batch.append(
            replace(event, payload=validate_payload(event.type, event.payload))
        )

    order: list[str] = []
    grouped: dict[str, list[Event]] = {}
    for event in batch:
        if event.run_id not in grouped:
            order.append(event.run_id)
        grouped.setdefault(event.run_id, []).append(event)

    ordered: list[Event] = []
    for run_id in order:
        ordered.extend(sorted(grouped[run_id], key=lambda event: event.seq))
    return ordered


def _summarize(batch: list[Event]) -> list[RunState]:
    grouped: dict[str, list[Event]] = {}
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
                    last.payload.get("error_message")
                    if status == "failed"
                    else None
                ),
            )
        )
    return runs


__all__ = ["PostgresEventStore"]
