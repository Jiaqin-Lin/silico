from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
from collections import deque
from collections.abc import Collection

from .bus import EventBus
from .protocol import EventStore
from .types import Event, EventType, InvalidEvent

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
        max_write_attempts: int = 3,
        skip: Collection[EventType] = (),
    ) -> None:
        if batch_size <= 0 or max_pending <= 0 or flush_interval_s <= 0:
            raise ValueError(
                "batch_size, max_pending and flush_interval_s must be positive"
            )
        if max_pending < batch_size:
            raise ValueError("max_pending must be at least batch_size")
        if max_write_attempts <= 0:
            raise ValueError("max_write_attempts must be positive")
        self._store = store
        self._batch_size = batch_size
        self._flush_interval_s = flush_interval_s
        self._max_pending = max_pending
        self._max_write_attempts = max_write_attempts
        self._skip = frozenset(skip)
        self._pending: deque[Event] = deque()
        self._buses: list[EventBus] = []
        self._wake = asyncio.Event()
        self._flush_lock = asyncio.Lock()
        self._worker: asyncio.Task[None] | None = None
        self._failures = 0
        self._dropped = 0
        self._closed = False

    def attach(self, bus: EventBus) -> None:
        if bus in self._buses:
            return
        self._buses.append(bus)
        bus.subscribe("*", self.record)

    @property
    def dropped(self) -> int:
        return self._dropped

    def record(self, event: Event) -> None:
        if self._closed or event.type in self._skip:
            return
        self._drop_oldest_if_full()
        self._pending.append(event)
        if event.type in _TERMINAL or len(self._pending) >= self._batch_size:
            self._wake.set()
        self._start_worker()

    def _drop_oldest_if_full(self) -> None:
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
        async with self._flush_lock:
            while self._pending:
                batch = list(itertools.islice(self._pending, self._batch_size))
                try:
                    await self._store.append(batch)
                except InvalidEvent:
                    logger.exception("dropping %d invalid events", len(batch))
                    self._drop(len(batch))
                    self._failures = 0
                    continue
                except Exception:
                    self._failures += 1
                    if self._failures == 1 or self._failures % 100 == 0:
                        logger.exception(
                            "event write failed (%d in a row); %d events stay queued",
                            self._failures,
                            len(self._pending),
                        )
                    if self._failures >= self._max_write_attempts:
                        logger.error(
                            "dropping %d events after %d failed writes",
                            len(batch),
                            self._failures,
                        )
                        self._drop(len(batch))
                        self._failures = 0
                        continue
                    return
                self._failures = 0
                self._pop(len(batch))

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker

        for _ in range(3):
            await self.flush()
            if not self._pending:
                return
            await asyncio.sleep(0.05)

        remaining = len(self._pending)
        if remaining:
            logger.error(
                "dropping %d events at shutdown: the store kept failing", remaining
            )
            self._drop(remaining)

    async def _run(self) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self._flush_interval_s)
            self._wake.clear()
            await self.flush()

    def _pop(self, count: int) -> None:
        for _ in range(count):
            self._pending.popleft()

    def _drop(self, count: int) -> None:
        self._pop(count)
        self._dropped += count


__all__ = ["BatchedEventSink"]
