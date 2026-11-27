"""A whole conversation, stored and traced in the real database.

Nothing here fakes storage: the loop writes through `PostgresSessionStore` and
the bus writes through `PostgresEventStore`, and the checks read the rows back.
"""

from __future__ import annotations

import asyncio
from typing import Any

from app.agent import Conversation
from app.agent.loop import AgentLoop
from app.core.messages import TextContent, ThinkingContent, ToolCallContent
from app.store import BatchedEventSink, EventBus, RunEvent
from app.store import events_postgres as mapper
from app.store.db import Database
from app.store.events_postgres import PostgresEventStore
from app.store.session_postgres import PostgresSessionStore
from tests.checks import assert_no_question_below_a_question
from tests.fakes import FakeLLM, assistant, make_payload, make_profile, make_registry
from tests.pg import postgres


async def run_events(database: Database, run_id: str) -> list[RunEvent]:
    async with database.transaction(readonly=True) as connection:
        return await mapper.select_run(connection, run_id)


def test_a_run_lands_in_the_transcript_and_the_trace() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresSessionStore(database)
            bus = EventBus()
            sink = BatchedEventSink(
                PostgresEventStore(database), batch_size=8, flush_interval_s=30
            )
            sink.attach(bus)

            recorder: list[dict[str, Any]] = []
            llm = FakeLLM(
                [
                    assistant(
                        TextContent(text="checking"),
                        ToolCallContent(id="c1", name="echo", arguments={"text": "hi"}),
                        stop_reason="tool_use",
                    ),
                    assistant(
                        ThinkingContent(thinking="done thinking"),
                        TextContent(text="done"),
                    ),
                ]
            )
            loop = AgentLoop(
                llm=llm,
                tools=make_registry(recorder),
                events=bus,
                store=store,
            )

            result = await loop.run(
                session_id="s1",
                user_input="use the tool",
                profile=make_profile(),
            )
            await sink.flush()

            # The transcript is one chain: each entry names the one before it.
            entries = await store.path("s1")
            assert [entry.message.role for entry in entries] == [
                "user",
                "assistant",
                "toolResult",
                "assistant",
            ]
            assert entries[0].parent_id is None
            assert [entry.parent_id for entry in entries[1:]] == [
                entry.id for entry in entries[:-1]
            ]
            assert entries[-1].message.thinking == "done thinking"

            # The trace says how it got there, and points into the transcript.
            events = await run_events(database, result.run_id)
            assert events[0].type == "run_started"
            assert events[-1].type == "run_finished"
            assert [event.seq for event in events] == list(range(1, len(events) + 1))

            stored_ids = {entry.id for entry in entries}
            announced = [
                event
                for event in events
                if event.type in {"message_end", "tool_finished"}
            ]
            # Two answers and the question announce a stored message; the tool
            # result announces itself through tool_finished.
            assert len(announced) == 4
            for event in announced:
                assert event.payload["message_id"] in stored_ids

            tool_finished = next(
                event for event in events if event.type == "tool_finished"
            )
            assert tool_finished.payload["content"] == "echo: hi"
            assert tool_finished.payload["is_error"] is False
            assert tool_finished.payload["duration_ms"] >= 0

            assert events[0].payload["request"]["model"] == "fake-model"
            assert events[0].payload["request"]["tools"] == ["echo"]

            await sink.close()

    asyncio.run(scenario())


def test_the_next_run_reads_the_tree_back() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresSessionStore(database)
            bus = EventBus()

            first = FakeLLM([assistant(TextContent(text="first answer"))])
            await AgentLoop(
                llm=first,
                tools=make_registry([]),
                events=bus,
                store=store,
            ).run(
                session_id="s1",
                user_input="first question",
                profile=make_profile(tools=()),
            )

            second = FakeLLM([assistant(TextContent(text="second answer"))])
            await AgentLoop(
                llm=second,
                tools=make_registry([]),
                events=bus,
                store=store,
            ).run(
                session_id="s1",
                user_input="second question",
                profile=make_profile(tools=()),
            )

            sent = second.requests[0]["messages"]
            assert [message.role for message in sent] == [
                "system",
                "user",
                "assistant",
                "user",
            ]
            assert sent[1].content == "first question"
            assert sent[2].text == "first answer"

            entries = await store.path("s1")
            assert len(entries) == 4

    asyncio.run(scenario())


def test_a_fork_below_an_answer_writes_a_second_path() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresSessionStore(database)
            bus = EventBus()
            sink = BatchedEventSink(
                PostgresEventStore(database), batch_size=8, flush_interval_s=30
            )
            sink.attach(bus)
            conversation = Conversation(
                loop=AgentLoop(
                    llm=FakeLLM(
                        [
                            assistant(TextContent(text="the answer")),
                            assistant(TextContent(text="the follow-up")),
                            assistant(TextContent(text="the other question")),
                        ]
                    ),
                    tools=make_registry([]),
                    events=bus,
                    store=store,
                ),
                store=store,
            )
            profile = make_profile(tools=())

            await conversation.say(
                session_id="s1", text="the question", profile=profile
            )
            answer = (await store.path("s1"))[-1].id
            await conversation.say(session_id="s1", text="a follow-up", profile=profile)
            left_behind = (await store.path("s1"))[-1].id

            result = await conversation.fork(
                session_id="s1",
                from_entry_id=answer,
                text="the other question",
                profile=profile,
            )

            # Both questions hang off the same answer: that is the fork.
            answers_children = [
                entry
                for entry in await store.all_entries("s1")
                if entry.parent_id == answer
            ]
            assert len(answers_children) == 2

            # The path the fork left is untouched and still readable on its own.
            old = await store.path("s1", up_to=left_behind)
            assert old[-1].message.text == "the follow-up"

            path = await store.path("s1")
            assert [entry.kind for entry in path] == [
                "user",
                "assistant",
                "user",
                "assistant",
            ]
            assert path[-1].message.text == "the other question"

            # The run recorded where it started, so a trace can show the fork.
            await sink.flush()
            started = (await run_events(database, result.run_id))[0]
            assert started.payload["current_entry_id"] == answer

            await assert_no_question_below_a_question(store, "s1")

            await sink.close()

    asyncio.run(scenario())


def test_deleting_a_session_leaves_its_trace() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresSessionStore(database)
            trace = PostgresEventStore(database)
            await store.ensure("s1", agent="test")
            event = RunEvent(
                type="run_started",
                session_id="s1",
                run_id="r1",
                seq=1,
                payload=make_payload(),
            )
            await trace.append([event])

            await store.delete("s1")

            # The transcript is gone; its trace is an independent log.
            assert await store.get("s1") is None
            stored = await trace.read_session("s1")
            assert [item.id for item in stored] == [event.id]

    asyncio.run(scenario())
