from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
from collections import deque
from collections.abc import Collection

from psycopg.types.json import Jsonb

from app.infra.db import Database

from .bus import EventBus
from .types import Event, EventType

logger = logging.getLogger(__name__)

_INSERT_SQL = """
insert into run_event (id, session_id, run_id, seq, type, payload, created_at)
values (%s, %s, %s, %s, %s, %s, %s)
on conflict (id) do nothing
"""

_TERMINAL: frozenset[EventType] = frozenset(
    {"run_finished", "run_failed", "run_cancelled"}
)


def _dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


class PostgresEventSink:
    def __init__(
        self,
        db: Database,
        *,
        batch_size: int = 64,
        flush_interval_s: float = 0.5,
        max_pending: int = 10_000,
        skip: Collection[EventType] = (),
    ) -> None:
        if batch_size <= 0 or max_pending <= 0 or flush_interval_s <= 0:
            raise ValueError(
                "batch_size, max_pending and flush_interval_s must be positive"
            )
        if max_pending < batch_size:
            raise ValueError("max_pending must be at least batch_size")
        self._db = db
        self._batch_size = batch_size
        self._flush_interval_s = flush_interval_s
        self._max_pending = max_pending
        self._skip = frozenset(skip)
        self._pending: deque[Event] = deque()
        self._wake = asyncio.Event()
        self._flush_lock = asyncio.Lock()
        self._worker: asyncio.Task[None] | None = None
        self._dropped = 0
        self._closed = False

    def attach(self, bus: EventBus) -> None:
        bus.subscribe("*", self.record)

    @property
    def dropped(self) -> int:
        return self._dropped

    def record(self, event: Event) -> None:
        """Buffer one event. Never blocks, never raises: the trace may lose a
        row, the run must not notice."""
        if self._closed or event.type in self._skip:
            return
        self._drop_oldest_if_full()
        self._pending.append(event)
        if event.type in _TERMINAL or len(self._pending) >= self._batch_size:
            self._wake.set()
        self._start_worker()

    def _drop_oldest_if_full(self) -> None:
        """A reader wants the newest rows, so the oldest are the ones to lose."""
        if len(self._pending) < self._max_pending:
            return
        self._pending.popleft()
        self._dropped += 1
        if self._dropped == 1 or self._dropped % 1000 == 0:
            logger.warning("event buffer full; dropped %d events so far", self._dropped)

    def _start_worker(self) -> None:
        if self._worker is None:
            self._worker = asyncio.create_task(self._run(), name="postgres-event-sink")

    async def flush(self) -> None:
        """Write what is buffered. A failed batch is dropped, not retried."""
        async with self._flush_lock:
            while self._pending:
                batch = list(itertools.islice(self._pending, self._batch_size))
                written = await self._write(batch)
                for _ in batch:
                    self._pending.popleft()
                if not written:
                    self._dropped += len(batch)
                    return

    async def close(self) -> None:
        self._closed = True
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker
        await self.flush()

    async def _run(self) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self._flush_interval_s)
            self._wake.clear()
            await self.flush()

    async def _write(self, batch: list[Event]) -> bool:
        """True when the rows landed. The caller dequeues either way."""
        rows = [
            (
                event.id,
                event.session_id,
                event.run_id,
                event.seq,
                event.type,
                Jsonb(event.data, dumps=_dumps),
                event.timestamp,
            )
            for event in batch
        ]
        try:
            async with (
                self._db.connection() as connection,
                connection.cursor() as cursor,
            ):
                await cursor.executemany(_INSERT_SQL, rows)
        except Exception:
            logger.exception(
                "dropping %d events: the database refused the write", len(batch)
            )
            return False
        return True
