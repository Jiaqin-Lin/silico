"""The trace is written while the run is running, so it is buffered.

A run must never wait on its own log, and a log that cannot be written must not
fail a run. That is one decision, and this class is the only place it is made:
it takes any `EventStore`, batches what the bus hands it, and drops what it
cannot keep. The store says whether a write landed; this says whether that
matters.

Everything here can be tested with a list — see `tests/test_event_sink.py`.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
from collections import deque
from collections.abc import Collection

from .bus import EventBus
from .protocol import EventStore
from .types import Event, EventType

logger = logging.getLogger(__name__)

_TERMINAL: frozenset[EventType] = frozenset(
    {"run_finished", "run_failed", "run_cancelled"}
)


class BatchedEventSink:
    def __init__(
        self,
        store: EventStore,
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
        self._store = store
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
            self._worker = asyncio.create_task(self._run(), name="event-sink-flush")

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
        try:
            await self._store.append(batch)
        except Exception:
            logger.exception(
                "dropping %d events: the store refused the write", len(batch)
            )
            return False
        return True


__all__ = ["BatchedEventSink"]
