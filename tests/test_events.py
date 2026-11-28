import asyncio
import logging

from app.core.ids import id_time_ms, new_id
from app.store import EventBus, RunEvent
from tests.fakes import SequenceIds, make_payload


def test_subscribe_and_emit() -> None:
    async def scenario() -> None:
        bus = EventBus()
        run = bus.start_run("s1")
        seen: list[str] = []

        def handler(event: RunEvent) -> None:
            seen.append(event.type)

        bus.subscribe("run_started", handler)
        await run.emit("run_started", **make_payload("run_started", agent="test"))
        await run.emit("turn_start", step=1)

        assert seen == ["run_started"]

    asyncio.run(scenario())


def test_wildcard_subscriber_receives_every_event() -> None:
    async def scenario() -> None:
        bus = EventBus()
        run = bus.start_run("s1")
        seen: list[str] = []

        bus.subscribe("*", lambda event: seen.append(event.type))
        await run.emit("run_started", **make_payload())
        await run.emit("turn_start", step=1)
        await run.emit(
            "run_finished", **make_payload("run_finished", stop_reason="completed")
        )

        assert seen == ["run_started", "turn_start", "run_finished"]

    asyncio.run(scenario())


def test_seq_counts_within_a_run_and_starts_over() -> None:
    async def scenario() -> None:
        bus = EventBus()
        seen: list[RunEvent] = []

        bus.subscribe("*", seen.append)
        first = bus.start_run("s1")
        await first.emit("run_started", **make_payload())
        await first.emit("turn_start", step=1)
        await first.emit(
            "run_finished", **make_payload("run_finished", stop_reason="completed")
        )

        second = bus.start_run("s1")
        await second.emit("run_started", **make_payload())

        assert first.run_id != second.run_id
        assert [(event.run_id, event.seq) for event in seen] == [
            (first.run_id, 1),
            (first.run_id, 2),
            (first.run_id, 3),
            (second.run_id, 1),
        ]

    asyncio.run(scenario())


def test_every_event_gets_its_own_id() -> None:
    async def scenario() -> None:
        bus = EventBus()
        run = bus.start_run("s1")
        seen: list[RunEvent] = []
        bus.subscribe("*", seen.append)

        for _ in range(3):
            await run.emit("turn_start", step=1)

        ids = [event.id for event in seen]
        assert len(set(ids)) == 3
        # The prefix is the time the id was made, and never goes backwards.
        stamps = [id_time_ms(identifier) for identifier in ids]
        assert stamps == sorted(stamps)

    asyncio.run(scenario())


def test_a_failing_handler_does_not_stop_the_others(caplog) -> None:  # type: ignore[no-untyped-def]
    async def scenario() -> None:
        bus = EventBus()
        run = bus.start_run("s1")
        seen: list[str] = []

        def boom(event: RunEvent) -> None:
            raise RuntimeError("subscriber is broken")

        bus.subscribe("*", boom, lambda event: seen.append(event.id))

        with caplog.at_level(logging.ERROR):
            await run.emit("run_started", **make_payload())

        assert len(seen) == 1
        assert "event handler failed" in caplog.text

    asyncio.run(scenario())


def test_run_ids_come_from_the_injected_source() -> None:
    async def scenario() -> None:
        bus = EventBus(ids=SequenceIds("run"))

        assert bus.start_run("s1").run_id == "run-1"
        assert bus.start_run("s2").run_id == "run-2"

    asyncio.run(scenario())


def test_ids_are_time_ordered_and_unique() -> None:
    first = new_id()
    second = new_id()

    assert id_time_ms(second) >= id_time_ms(first)
    assert first[14] == "7"
    assert first[19] in "89ab"
    assert len({new_id() for _ in range(1000)}) == 1000
