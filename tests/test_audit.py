"""Audit translation: one agent event stream in, one durable run trace out."""

from __future__ import annotations

import asyncio
from typing import Any

from app.agent.audit import Auditor
from app.core.events import (
    MessageEnd,
    MessageStart,
    MessageUpdate,
    ToolExecutionEnd,
    ToolExecutionStart,
    TurnEnd,
    TurnStart,
)
from app.core.messages import (
    AssistantMessage,
    Delta,
    TextContent,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from app.store import RunEvent
from tests.fakes import InMemorySessionStore, SequenceIds, make_bus


def build() -> tuple[InMemorySessionStore, Auditor, list[RunEvent]]:
    store = InMemorySessionStore()
    events: list[RunEvent] = []
    auditor = Auditor(store=store, bus=make_bus(events))
    return store, auditor, events


async def start(store: InMemorySessionStore, auditor: Auditor) -> None:
    await store.ensure("s1", agent="test")
    await auditor.start_run(
        "s1",
        agent="test",
        input="hi",
        request={"system_prompt": "test"},
        current_entry_id=None,
    )


def test_message_lifecycle_uses_the_entry_id_for_every_event() -> None:
    async def scenario() -> None:
        store, auditor, events = build()
        await start(store, auditor)
        message = UserMessage(content="hi")

        await auditor.handle(TurnStart())
        await auditor.handle(MessageStart(message=message))
        await auditor.handle(MessageEnd(message=message))

        assert [event.type for event in events] == [
            "run_started",
            "turn_start",
            "message_start",
            "message_end",
        ]
        started = next(event for event in events if event.type == "message_start")
        ended = next(event for event in events if event.type == "message_end")
        assert started.payload["message_id"] == ended.payload["message_id"]
        entries = await store.path("s1")
        assert [entry.id for entry in entries] == [started.payload["message_id"]]
        assert [event.payload["step"] for event in events[1:]] == [1, 1, 1]

    asyncio.run(scenario())


def test_entry_ids_come_from_the_injected_source() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore(ids=SequenceIds("entry"))
        auditor = Auditor(store=store, bus=make_bus([]), ids=SequenceIds("msg"))
        await start(store, auditor)
        message = UserMessage(content="hi")

        await auditor.handle(TurnStart())
        await auditor.handle(MessageStart(message=message))
        await auditor.handle(MessageEnd(message=message))

        assert [entry.id for entry in await store.path("s1")] == ["msg-1"]

    asyncio.run(scenario())


def test_deltas_name_the_open_message_and_keep_their_order() -> None:
    async def scenario() -> None:
        store, auditor, events = build()
        await start(store, auditor)
        assistant = AssistantMessage(content=[TextContent(text="hi")])

        await auditor.handle(TurnStart())
        await auditor.handle(MessageStart(message=AssistantMessage()))
        await auditor.handle(
            MessageUpdate(message=assistant, delta=Delta(kind="text", text="h"))
        )
        await auditor.handle(
            MessageUpdate(message=assistant, delta=Delta(kind="text", text="i"))
        )
        await auditor.handle(MessageEnd(message=assistant))

        deltas = [event for event in events if event.type == "message_delta"]
        assert [delta.payload["delta"] for delta in deltas] == ["h", "i"]
        started = next(event for event in events if event.type == "message_start")
        assert {delta.payload["message_id"] for delta in deltas} == {
            started.payload["message_id"]
        }

    asyncio.run(scenario())


def test_a_tool_result_finishes_the_tool_and_skips_message_events() -> None:
    async def scenario() -> None:
        store, auditor, events = build()
        await start(store, auditor)
        message = ToolResultMessage(
            tool_call_id="c1", tool_name="echo", content="echo: hi"
        )

        await auditor.handle(TurnStart())
        await auditor.handle(
            ToolExecutionStart(
                tool_call_id="c1", tool_name="echo", arguments={"text": "hi"}
            )
        )
        await auditor.handle(
            ToolExecutionEnd(
                tool_call_id="c1",
                tool_name="echo",
                content="echo: hi",
                details="echo: hi",
                is_error=False,
                duration_ms=3.0,
            )
        )
        await auditor.handle(MessageStart(message=message))
        await auditor.handle(MessageEnd(message=message))

        assert [event.type for event in events] == [
            "run_started",
            "turn_start",
            "tool_started",
            "tool_finished",
        ]
        finished = events[-1]
        entries = await store.path("s1")
        assert finished.payload["message_id"] == entries[0].id
        assert finished.payload["content"] == "echo: hi"
        assert finished.payload["duration_ms"] == 3.0

    asyncio.run(scenario())


def test_announced_message_end_does_not_store_the_message() -> None:
    async def scenario() -> None:
        store, auditor, events = build()
        await start(store, auditor)
        failed = AssistantMessage(error_message="prompt is too long")

        await auditor.handle(TurnStart())
        await auditor.handle(MessageStart(message=failed))
        await auditor.announce_message_end(failed)

        ended = [event for event in events if event.type == "message_end"]
        assert len(ended) == 1
        assert ended[0].payload["message"]["error_message"] == "prompt is too long"
        assert await store.messages("s1") == []

    asyncio.run(scenario())


def test_run_lifecycle_keeps_the_existing_payload_shape() -> None:
    async def scenario() -> None:
        store, auditor, events = build()
        await start(store, auditor)
        usage = Usage(input_tokens=1, output_tokens=2, total_tokens=3)

        await auditor.finish_run(
            stop_reason="completed",
            output="done",
            steps=1,
            usage=usage,
            duration_ms=5.0,
        )

        finished = events[-1]
        assert finished.type == "run_finished"
        assert finished.payload["usage"]["total_tokens"] == 3
        assert finished.payload["stop_reason"] == "completed"

    asyncio.run(scenario())


def test_turn_end_reports_the_stop_reason_of_its_message() -> None:
    async def scenario() -> None:
        store, auditor, events = build()
        await start(store, auditor)
        message: Any = AssistantMessage(stop_reason="tool_use")

        await auditor.handle(TurnStart())
        await auditor.handle(TurnEnd(message=message, tool_results=[]))

        assert events[-1].type == "turn_end"
        assert events[-1].payload["stop_reason"] == "tool_use"

    asyncio.run(scenario())
