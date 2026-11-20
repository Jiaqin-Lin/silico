import asyncio
import logging

from app.infra.events import Event, EventBus


def test_subscribe_emit_and_unsubscribe() -> None:
    async def scenario() -> None:
        bus = EventBus()
        seen: list[str] = []

        def handler(event: Event) -> None:
            seen.append(event.type)

        bus.subscribe("run_started", handler)
        await bus.emit("run_started", "s1", agent="test")
        bus.unsubscribe("run_started", handler)
        await bus.emit("run_started", "s1", agent="test")

        assert seen == ["run_started"]

    asyncio.run(scenario())


def test_wildcard_subscriber_receives_every_event() -> None:
    async def scenario() -> None:
        bus = EventBus()
        seen: list[str] = []

        bus.subscribe("*", lambda event: seen.append(event.type))
        await bus.emit("run_started", "s1")
        await bus.emit("turn_start", "s1", step=1)
        await bus.emit("run_finished", "s1", stop_reason="completed")

        assert seen == ["run_started", "turn_start", "run_finished"]

    asyncio.run(scenario())


def test_seq_counts_per_session() -> None:
    async def scenario() -> None:
        bus = EventBus()
        seen: list[Event] = []

        bus.subscribe("*", seen.append)
        await bus.emit("run_started", "s1")
        await bus.emit("turn_start", "s1", step=1)
        await bus.emit("run_started", "s2")
        await bus.emit("turn_end", "s1", step=1)

        assert [(event.session_id, event.seq) for event in seen] == [
            ("s1", 1),
            ("s1", 2),
            ("s2", 1),
            ("s1", 3),
        ]

    asyncio.run(scenario())


def test_failing_handler_does_not_block_others(caplog) -> None:
    async def scenario() -> None:
        bus = EventBus()
        seen: list[str] = []

        def broken(event: Event) -> None:
            raise RuntimeError("boom")

        bus.subscribe("run_started", broken)
        bus.subscribe("run_started", lambda event: seen.append(event.type))

        await bus.emit("run_started", "s1")

        assert seen == ["run_started"]

    with caplog.at_level(logging.ERROR):
        asyncio.run(scenario())

    assert "event handler failed" in caplog.text


def test_to_dict_includes_session_seq_and_data() -> None:
    event = Event(type="turn_start", session_id="s1", seq=2, data={"step": 2})
    payload = event.to_dict()

    assert payload["type"] == "turn_start"
    assert payload["session_id"] == "s1"
    assert payload["seq"] == 2
    assert payload["step"] == 2
    assert "timestamp" in payload
