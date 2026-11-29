"""Compaction through the session: manual, at the threshold, and after a bad turn."""

from __future__ import annotations

import asyncio

import pytest

from app.agent.compaction import CompactionError, NothingToCompact
from app.agent.session import SessionBusy
from app.core.messages import (
    CompactionSummaryMessage,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from app.store import CompactionEntry, RunEvent, project
from tests.fakes import (
    FakeLLM,
    GatedLLM,
    InMemorySessionStore,
    assistant,
    declared_registry,
    entries,
    make_bus,
    make_config,
    make_registry,
    session_over,
)
from tests.helpers import SUMMARY, loop_for, seed


def test_manual_compaction_writes_a_summary_entry() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=4)
        loop, llm = loop_for(store, [assistant(TextContent(text=SUMMARY))])
        config = make_config(tools=(), keep_recent_tokens=250)

        result = await loop.compact(
            session_id="s1", config=config, instructions="the open questions"
        )

        prompt = llm.requests[0]["messages"][1].content
        assert prompt.endswith("Additional focus: the open questions")
        path = await store.path("s1")
        entry = path[-1]
        assert isinstance(entry, CompactionEntry)
        assert entry.id == result.entry_id
        assert entry.summary == SUMMARY
        assert entry.first_kept_entry_id in {item.id for item in path}
        assert entry.tokens_before == result.tokens_before == 412
        assert result.tokens_after < result.tokens_before

    asyncio.run(scenario())


def test_manual_compaction_writes_the_files_the_tools_declared() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await store.ensure("s1", agent="tester")
        await store.append("s1", entries(UserMessage(content="work on files")))
        await store.append(
            "s1",
            entries(
                assistant(
                    ToolCallContent(id="c1", name="look", arguments={"path": "a.txt"}),
                    ToolCallContent(
                        id="c2", name="change", arguments={"path": "b.txt"}
                    ),
                    stop_reason="tool_use",
                )
            ),
        )
        await store.append(
            "s1",
            entries(
                ToolResultMessage(tool_call_id="c1", tool_name="look", content="seen"),
                ToolResultMessage(
                    tool_call_id="c2", tool_name="change", content="changed"
                ),
            ),
        )
        await store.append("s1", entries(UserMessage(content="keep this turn")))

        llm = FakeLLM([assistant(TextContent(text=SUMMARY))])
        loop = session_over(
            store,
            stream_fn=llm,
            tools=declared_registry(),
            events=make_bus([]),
        )

        await loop.compact(
            session_id="s1",
            config=make_config(tools=("look", "change"), keep_recent_tokens=1),
        )

        summary = next(
            entry.to_message()
            for entry in await store.path("s1")
            if isinstance(entry, CompactionEntry)
        )
        assert summary.read_files == ["a.txt"]
        assert summary.modified_files == ["b.txt"]
        assert "<read-files>\na.txt\n</read-files>" in summary.summary
        assert "<modified-files>\nb.txt\n</modified-files>" in summary.summary

    asyncio.run(scenario())


def test_compaction_waits_for_the_running_turn() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=4)
        started = asyncio.Event()
        release = asyncio.Event()
        llm = GatedLLM(
            [
                assistant(TextContent(text="busy")),
                assistant(TextContent(text=SUMMARY)),
            ],
            started,
            release,
        )
        conversation = session_over(
            store,
            stream_fn=llm,
            tools=make_registry([]),
            events=make_bus([]),
        )
        config = make_config(tools=(), keep_recent_tokens=250)

        run = asyncio.create_task(
            conversation.say(session_id="s1", text="go", config=config)
        )
        await started.wait()

        with pytest.raises(SessionBusy):
            await conversation.compact(session_id="s1", config=config)

        release.set()
        await run

    asyncio.run(scenario())


def test_manual_compaction_refuses_a_session_that_fits() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=1)
        loop, _ = loop_for(store, [])

        with pytest.raises(NothingToCompact):
            await loop.compact(
                session_id="s1",
                config=make_config(tools=(), keep_recent_tokens=20_000),
            )

    asyncio.run(scenario())


def test_a_failed_summary_writes_nothing() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=4)
        loop, _ = loop_for(
            store,
            [assistant(TextContent(text="half a summ"), stop_reason="length")],
        )
        before = await store.messages("s1")

        with pytest.raises(CompactionError, match="output token limit"):
            await loop.compact(
                session_id="s1",
                config=make_config(tools=(), keep_recent_tokens=250),
            )

        assert await store.messages("s1") == before

    asyncio.run(scenario())


def test_the_next_run_sends_the_summary_instead_of_the_old_turns() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=4)
        llm = FakeLLM(
            [
                assistant(TextContent(text=SUMMARY)),
                assistant(TextContent(text="answered from the summary")),
            ]
        )
        conversation = session_over(
            store,
            stream_fn=llm,
            tools=make_registry([]),
            events=make_bus([]),
        )
        config = make_config(tools=(), keep_recent_tokens=250)

        await conversation.compact(session_id="s1", config=config)
        result = await conversation.say(session_id="s1", text="carry on", config=config)

        assert result.output == "answered from the summary"
        sent = llm.requests[-1]["messages"]
        assert isinstance(sent[1], CompactionSummaryMessage)
        assert sent[1].summary == SUMMARY
        assert [message.role for message in sent[2:]] == [
            "user",
            "assistant",
            "user",
            "assistant",
            "user",
        ]

    asyncio.run(scenario())


def test_going_over_the_threshold_compacts_before_the_request() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=2)
        events: list[RunEvent] = []
        llm = FakeLLM(
            [
                assistant(TextContent(text=SUMMARY)),
                assistant(TextContent(text="done")),
            ]
        )
        loop = session_over(
            store,
            stream_fn=llm,
            tools=make_registry([]),
            events=make_bus(events),
        )
        config = make_config(
            tools=(),
            context_window=20,
            reserve_tokens=0,
            keep_recent_tokens=1,
        )

        result = await loop.say(session_id="s1", text="third question", config=config)

        assert result.stop_reason == "completed"
        assert result.output == "done"
        assert "summarization assistant" in llm.requests[0]["messages"][0].content
        sent = llm.requests[1]["messages"]
        assert isinstance(sent[1], CompactionSummaryMessage)
        assert sent[2].content == "third question"

        starts = [event for event in events if event.type == "compaction_start"]
        ends = [event for event in events if event.type == "compaction_end"]
        assert [event.payload["reason"] for event in starts] == ["threshold"]
        assert ends[0].payload["tokens_after"] is not None
        assert ends[0].payload["will_retry"] is False
        assert [message.role for message in project(await store.path("s1"))] == [
            "compactionSummary",
            "user",
            "assistant",
        ]

    asyncio.run(scenario())


def test_the_reserve_moves_the_threshold() -> None:
    async def scenario() -> None:
        compacted: list[bool] = []
        for reserve in (9_900, 0):
            store = InMemorySessionStore()
            await seed(store, turns=2)
            llm = FakeLLM(
                [
                    assistant(TextContent(text=SUMMARY)),
                    assistant(TextContent(text="done")),
                ]
            )
            loop = session_over(
                store,
                stream_fn=llm,
                tools=make_registry([]),
                events=make_bus([]),
            )
            config = make_config(
                tools=(),
                context_window=10_000,
                reserve_tokens=reserve,
                keep_recent_tokens=1,
            )

            await loop.say(session_id="s1", text="third question", config=config)

            first = llm.requests[0]["messages"][0].content
            compacted.append("summarization assistant" in first)

        assert compacted == [True, False]

    asyncio.run(scenario())


def test_an_overflow_error_is_compacted_and_retried_once() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=2)
        events: list[RunEvent] = []
        overflow = assistant(
            stop_reason="error",
            error_message="prompt is too long: 90000 tokens > 80000 maximum",
        )
        llm = FakeLLM(
            [
                overflow,
                assistant(TextContent(text=SUMMARY)),
                assistant(TextContent(text="recovered")),
            ]
        )
        loop = session_over(
            store,
            stream_fn=llm,
            tools=make_registry([]),
            events=make_bus(events),
        )
        config = make_config(tools=(), keep_recent_tokens=1)

        result = await loop.say(session_id="s1", text="third question", config=config)

        assert result.stop_reason == "completed"
        assert result.output == "recovered"
        assert result.steps == 2
        reasons = [
            event.payload["reason"]
            for event in events
            if event.type == "compaction_start"
        ]
        assert reasons == ["overflow"]
        ends = [event for event in events if event.type == "compaction_end"]
        assert ends[0].payload["will_retry"] is True
        stored = await store.messages("s1")
        assert [message.role for message in stored] == [
            "user",
            "assistant",
            "user",
            "assistant",
            "user",
            "compactionSummary",
            "assistant",
        ]
        assert not any(
            message.role == "assistant" and message.stop_reason == "error"
            for message in stored
        )

    asyncio.run(scenario())


def test_a_second_overflow_is_reported() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=2)
        events: list[RunEvent] = []
        llm = FakeLLM(
            [
                assistant(
                    stop_reason="error",
                    error_message="prompt is too long: 90000 tokens > 80000 maximum",
                ),
                assistant(TextContent(text=SUMMARY)),
                assistant(
                    stop_reason="error",
                    error_message="prompt is too long: 91000 tokens > 80000 maximum",
                ),
            ]
        )
        loop = session_over(
            store,
            stream_fn=llm,
            tools=make_registry([]),
            events=make_bus(events),
        )
        config = make_config(tools=(), keep_recent_tokens=1)

        result = await loop.say(session_id="s1", text="third question", config=config)

        assert result.stop_reason == "error"
        assert "91000 tokens" in result.error_message
        assert [event.type for event in events].count("compaction_start") == 1
        assert [event.type for event in events].count("run_failed") == 1

    asyncio.run(scenario())


def test_a_truncated_answer_is_compacted_and_retried_once() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=2)
        llm = FakeLLM(
            [
                assistant(stop_reason="length", usage=Usage(output_tokens=5)),
                assistant(TextContent(text=SUMMARY)),
                assistant(TextContent(text="recovered")),
            ]
        )
        loop = session_over(
            store,
            stream_fn=llm,
            tools=make_registry([]),
            events=make_bus([]),
        )
        config = make_config(tools=(), max_tokens=1000, keep_recent_tokens=1)

        result = await loop.say(session_id="s1", text="third question", config=config)

        assert result.stop_reason == "completed"
        assert result.output == "recovered"
        assert result.steps == 2

    asyncio.run(scenario())


def test_a_tool_turn_over_the_threshold_compacts_before_the_next_request() -> None:
    """The check lives in `prepare_request`, so a turn with no request between
    its tool result and the next call still gets compacted in time."""

    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=1)
        events: list[RunEvent] = []
        llm = FakeLLM(
            [
                assistant(
                    ToolCallContent(
                        id="c1", name="echo", arguments={"text": "x" * 350}
                    ),
                    stop_reason="tool_use",
                ),
                assistant(TextContent(text=SUMMARY)),
                assistant(TextContent(text="done")),
            ]
        )
        loop = session_over(
            store,
            stream_fn=llm,
            tools=make_registry([]),
            events=make_bus(events),
        )
        config = make_config(
            tools=("echo",),
            context_window=150,
            reserve_tokens=0,
            keep_recent_tokens=1,
        )

        result = await loop.say(session_id="s1", text="go", config=config)

        assert result.output == "done"
        reasons = [
            event.payload["reason"]
            for event in events
            if event.type == "compaction_start"
        ]
        assert reasons == ["threshold"]
        sent = llm.requests[2]["messages"]
        assert isinstance(sent[1], CompactionSummaryMessage)

    asyncio.run(scenario())
