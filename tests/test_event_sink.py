"""The trace's buffer: when it writes, and what it loses.

Nothing here needs a database. `EventStore` is the seam, so a list is enough to
see the policy — batching, the full-buffer drop, the skip list, and a store
that refuses everything.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from app.store import BatchedEventSink, EventBus, RunEvent
from tests.fakes import make_payload


class ListStore:
    """An `EventStore` that keeps what it is given, and can be told to fail."""

    def __init__(self) -> None:
        self.written: list[RunEvent] = []
        self.refuse = False

    async def append(self, events: Sequence[RunEvent]) -> None:
        if self.refuse:
            raise RuntimeError("the store refused the write")
        self.written.extend(events)

    async def read_run(self, run_id: str) -> list[RunEvent]:
        return [event for event in self.written if event.run_id == run_id]

    async def read_session(self, session_id: str) -> list[RunEvent]:
        return [event for event in self.written if event.session_id == session_id]


def event(kind: str = "turn_start", seq: int = 1) -> RunEvent:
    return RunEvent(
        type=kind,
        session_id="s1",
        run_id="r1",
        seq=seq,
        payload=make_payload(kind),
    )


def test_events_wait_in_the_buffer_until_flushed() -> None:
    async def scenario() -> None:
        store = ListStore()
        bus = EventBus()
        sink = BatchedEventSink(store, batch_size=10, flush_interval_s=30)
        sink.attach(bus)
        run = bus.start_run("s1")

        await run.emit(
            "run_started",
            **make_payload(
                "run_started",
                agent="tester",
                request={"model": "test", "system_prompt": "test"},
            ),
        )
        await run.emit(
            "message_delta",
            **make_payload("message_delta", kind="thinking", delta="想一想"),
        )
        await run.emit(
            "tool_finished",
            **make_payload("tool_finished", tool_name="echo", content="hi"),
        )

        assert store.written == []
        await sink.flush()

        assert [(e.run_id, e.seq, e.type) for e in store.written] == [
            (run.run_id, 1, "run_started"),
            (run.run_id, 2, "message_delta"),
            (run.run_id, 3, "tool_finished"),
        ]
        assert store.written[0].payload["request"]["model"] == "test"
        assert store.written[1].payload["delta"] == "想一想"

        await sink.close()

    asyncio.run(scenario())


def test_close_writes_what_is_left() -> None:
    async def scenario() -> None:
        store = ListStore()
        sink = BatchedEventSink(store, batch_size=100, flush_interval_s=30)
        for seq in range(1, 6):
            sink.record(event(seq=seq))

        await sink.close()

        assert len(store.written) == 5
        assert sink.dropped == 0

    asyncio.run(scenario())


def test_a_full_buffer_drops_the_oldest() -> None:
    async def scenario() -> None:
        # No await between records, so the background task never runs and the
        # buffer really fills up.
        store = ListStore()
        sink = BatchedEventSink(store, batch_size=2, max_pending=2, flush_interval_s=30)
        for seq in range(1, 6):
            sink.record(event(seq=seq))

        assert sink.dropped == 3
        await sink.close()
        assert [e.seq for e in store.written] == [4, 5]

    asyncio.run(scenario())


def test_skipped_types_are_never_written() -> None:
    async def scenario() -> None:
        store = ListStore()
        sink = BatchedEventSink(store, flush_interval_s=30, skip={"message_delta"})
        sink.record(event("message_delta", seq=1))
        sink.record(event("message_end", seq=2))

        await sink.close()

        assert [e.type for e in store.written] == ["message_end"]

    asyncio.run(scenario())


def test_a_failed_write_keeps_the_events_for_the_next_try() -> None:
    async def scenario() -> None:
        store = ListStore()
        store.refuse = True
        sink = BatchedEventSink(store, flush_interval_s=30)
        sink.record(event())

        # The caller is the agent loop; a lost event must not fail a run.
        await sink.flush()
        assert sink.dropped == 0
        assert store.written == []

        store.refuse = False
        await sink.flush()
        assert sink.dropped == 0
        assert [item.seq for item in store.written] == [1]
        await sink.close()

    asyncio.run(scenario())


def test_a_poison_batch_is_dropped_after_repeated_failures() -> None:
    async def scenario() -> None:
        store = ListStore()
        store.refuse = True
        sink = BatchedEventSink(store, flush_interval_s=30, max_write_attempts=2)
        sink.record(event())

        await sink.flush()
        assert sink.dropped == 0
        await sink.flush()
        assert sink.dropped == 1
        await sink.close()

    asyncio.run(scenario())
