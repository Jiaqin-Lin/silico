"""Compaction through the session: manual, at the threshold, and after a bad turn."""

from __future__ import annotations

import asyncio
from pathlib import Path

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
    content_text,
)
from app.store import (
    CompactionEntry,
    ContextEditEntry,
    SessionWriteError,
    project,
)
from tests.fakes import (
    FakeLLM,
    GatedLLM,
    assistant,
    declared_registry,
    entries,
    file_store,
    make_config,
    make_registry,
    session_for,
)
from tests.helpers import SUMMARY, loop_for, seed


async def seeded(tmp_path: Path, turns: int, *, keep: int = 250):  # type: ignore[no-untyped-def]
    store = file_store(tmp_path / "sessions")
    record = await store.create(agent="test", cwd=str(tmp_path))
    await seed(store, record.id, turns=turns)
    return store, record


def test_manual_compaction_writes_a_summary_entry(tmp_path: Path) -> None:
    async def scenario() -> None:
        store, record = await seeded(tmp_path, 4)
        loop, llm = loop_for(
            store,
            record,
            [assistant(TextContent(text=SUMMARY))],
            config=make_config(tools=(), keep_recent_tokens=250),
        )

        result = await loop.compact(instructions="the open questions")

        prompt = content_text(llm.requests[0]["messages"][1].content)
        assert prompt.endswith("Additional focus: the open questions")
        path = await store.path(record.id)
        entry = path[-1]
        assert isinstance(entry, CompactionEntry)
        assert entry.id == result.entry_id
        assert entry.summary == SUMMARY
        assert entry.first_kept_entry_id in {item.id for item in path}
        assert entry.tokens_before == result.tokens_before == 412
        assert entry.tokens_after == result.tokens_after < result.tokens_before
        assert entry.reason == "manual"

    asyncio.run(scenario())


def test_manual_compaction_writes_the_files_the_tools_declared(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        await store.append(
            record.id, entries(UserMessage(content=[TextContent(text="work on files")]))
        )
        await store.append(
            record.id,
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
            record.id,
            entries(
                ToolResultMessage(
                    tool_call_id="c1",
                    tool_name="look",
                    content=[TextContent(text="seen")],
                ),
                ToolResultMessage(
                    tool_call_id="c2",
                    tool_name="change",
                    content=[TextContent(text="changed")],
                ),
            ),
        )
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="keep this turn")])),
        )

        loop, _ = loop_for(
            store,
            record,
            [assistant(TextContent(text=SUMMARY))],
            tools=declared_registry(),
            config=make_config(tools=("look", "change"), keep_recent_tokens=1),
        )

        await loop.compact()

        summary = next(
            entry.to_message()
            for entry in await store.path(record.id)
            if isinstance(entry, CompactionEntry)
        )
        assert summary.read_files == ["a.txt"]
        assert summary.modified_files == ["b.txt"]
        assert "<read-files>\na.txt\n</read-files>" in summary.summary
        assert "<modified-files>\nb.txt\n</modified-files>" in summary.summary

    asyncio.run(scenario())


def test_compaction_waits_for_the_running_turn(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        await seed(store, record.id, turns=4)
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
        conversation = session_for(
            store,
            record,
            llm,
            tools=make_registry([]),
            config=make_config(tools=(), keep_recent_tokens=250),
        )

        run = asyncio.create_task(conversation.say("go"))
        await started.wait()

        with pytest.raises(SessionBusy):
            await conversation.compact()

        release.set()
        await run

    asyncio.run(scenario())


def test_manual_compaction_refuses_a_session_that_fits(tmp_path: Path) -> None:
    async def scenario() -> None:
        store, record = await seeded(tmp_path, 1)
        loop, _ = loop_for(
            store,
            record,
            [],
            config=make_config(tools=(), keep_recent_tokens=20_000),
        )

        with pytest.raises(NothingToCompact):
            await loop.compact()

    asyncio.run(scenario())


def test_a_failed_summary_writes_nothing(tmp_path: Path) -> None:
    async def scenario() -> None:
        store, record = await seeded(tmp_path, 4)
        loop, _ = loop_for(
            store,
            record,
            [assistant(TextContent(text="half a summ"), stop_reason="length")],
            config=make_config(tools=(), keep_recent_tokens=250),
        )
        before = await store.path(record.id)

        with pytest.raises(CompactionError, match="output token limit"):
            await loop.compact()

        assert await store.path(record.id) == before

    asyncio.run(scenario())


def test_a_store_failure_while_writing_the_summary_is_not_swallowed(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store, record = await seeded(tmp_path, 4)
        loop, _ = loop_for(
            store,
            record,
            [assistant(TextContent(text=SUMMARY))],
            config=make_config(tools=(), keep_recent_tokens=250),
        )
        original = store.append

        async def fail_on_summary(session_id, entries):  # type: ignore[no-untyped-def]
            if any(isinstance(entry, CompactionEntry) for entry in entries):
                raise SessionWriteError("disk full")
            return await original(session_id, entries)

        store.append = fail_on_summary  # type: ignore[method-assign]

        with pytest.raises(SessionWriteError, match="disk full"):
            await loop.compact()

    asyncio.run(scenario())


def test_the_next_run_sends_the_summary_instead_of_the_old_turns(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store, record = await seeded(tmp_path, 4)
        llm = FakeLLM(
            [
                assistant(TextContent(text=SUMMARY)),
                assistant(TextContent(text="answered from the summary")),
            ]
        )
        conversation = session_for(
            store,
            record,
            llm,
            tools=make_registry([]),
            config=make_config(tools=(), keep_recent_tokens=250),
        )

        await conversation.compact()
        result = await conversation.say("carry on")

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


def test_going_over_the_threshold_compacts_before_the_request(tmp_path: Path) -> None:
    async def scenario() -> None:
        store, record = await seeded(tmp_path, 2)
        llm = FakeLLM(
            [
                assistant(TextContent(text=SUMMARY)),
                assistant(TextContent(text="done")),
            ]
        )
        loop = session_for(
            store,
            record,
            llm,
            tools=make_registry([]),
            config=make_config(
                tools=(),
                context_window=20,
                reserve_tokens=0,
                keep_recent_tokens=1,
            ),
        )

        result = await loop.say("third question")

        assert result.stop_reason == "completed"
        assert result.output == "done"
        assert "summarization assistant" in llm.requests[0]["messages"][0].content
        sent = llm.requests[1]["messages"]
        assert isinstance(sent[1], CompactionSummaryMessage)
        assert content_text(sent[2].content) == "third question"

        path = await store.path(record.id)
        assert [message.role for message in project(path)] == [
            "compactionSummary",
            "user",
            "assistant",
        ]
        compaction = next(entry for entry in path if entry.type == "compaction")
        assert compaction.reason == "threshold"

    asyncio.run(scenario())


def test_the_reserve_moves_the_threshold(tmp_path: Path) -> None:
    async def scenario() -> None:
        compacted: list[bool] = []
        for reserve in (9_900, 0):
            store = file_store(tmp_path / f"reserve-{reserve}")
            record = await store.create(agent="test", cwd=str(tmp_path))
            await seed(store, record.id, turns=2)
            llm = FakeLLM(
                [
                    assistant(TextContent(text=SUMMARY)),
                    assistant(TextContent(text="done")),
                ]
            )
            loop = session_for(
                store,
                record,
                llm,
                tools=make_registry([]),
                config=make_config(
                    tools=(),
                    context_window=10_000,
                    reserve_tokens=reserve,
                    keep_recent_tokens=1,
                ),
            )

            await loop.say("third question")

            first = llm.requests[0]["messages"][0].content
            compacted.append("summarization assistant" in first)

        assert compacted == [True, False]

    asyncio.run(scenario())


def test_the_system_prompt_counts_toward_the_threshold(tmp_path: Path) -> None:
    """The prompt is not in the stored history, but it is part of the request."""

    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        for turn in range(2):
            await store.append(
                record.id,
                entries(
                    UserMessage(content=[TextContent(text=f"q{turn}")]),
                    assistant(TextContent(text="a" * 20)),
                ),
            )
        llm = FakeLLM(
            [
                assistant(TextContent(text=SUMMARY)),
                assistant(TextContent(text="done")),
            ]
        )
        loop = session_for(
            store,
            record,
            llm,
            tools=make_registry([]),
            config=make_config(
                tools=(),
                context_window=17,
                reserve_tokens=0,
                keep_recent_tokens=1,
            ),
        )

        result = await loop.say("go")

        assert result.output == "done"
        assert "summarization assistant" in llm.requests[0]["messages"][0].content

    asyncio.run(scenario())


def test_an_overflow_error_is_compacted_and_retried_once(tmp_path: Path) -> None:
    async def scenario() -> None:
        store, record = await seeded(tmp_path, 2)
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
        loop = session_for(
            store,
            record,
            llm,
            tools=make_registry([]),
            config=make_config(tools=(), keep_recent_tokens=1),
        )

        result = await loop.say("third question")

        assert result.stop_reason == "completed"
        assert result.output == "recovered"
        assert result.steps == 2

        path = await store.path(record.id)
        assert isinstance(path[-2], CompactionEntry)
        assert isinstance(path[-3], ContextEditEntry)
        assert path[-2].reason == "overflow"
        # The failed answer is still in the file, but no longer in context.
        assert any(
            entry.type == "message"
            and entry.message.role == "assistant"
            and entry.message.stop_reason == "error"
            for entry in path
        )
        assert not any(
            message.role == "assistant" and message.stop_reason == "error"
            for message in project(path)
        )
        retried = llm.requests[2]["messages"]
        assert [message.role for message in retried] == [
            "system",
            "compactionSummary",
            "user",
        ]
        assert content_text(retried[-1].content) == "third question"

    asyncio.run(scenario())


def test_a_second_overflow_is_reported(tmp_path: Path) -> None:
    async def scenario() -> None:
        store, record = await seeded(tmp_path, 2)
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
        loop = session_for(
            store,
            record,
            llm,
            tools=make_registry([]),
            config=make_config(tools=(), keep_recent_tokens=1),
        )

        result = await loop.say("third question")

        assert result.stop_reason == "error"
        assert "91000 tokens" in result.error_message
        assert (
            sum(
                1
                for entry in await store.path(record.id)
                if isinstance(entry, CompactionEntry)
            )
            == 1
        )

    asyncio.run(scenario())


def test_a_truncated_answer_is_compacted_and_retried_once(tmp_path: Path) -> None:
    async def scenario() -> None:
        store, record = await seeded(tmp_path, 2)
        llm = FakeLLM(
            [
                assistant(stop_reason="length", usage=Usage(output_tokens=5)),
                assistant(TextContent(text=SUMMARY)),
                assistant(TextContent(text="recovered")),
            ]
        )
        loop = session_for(
            store,
            record,
            llm,
            tools=make_registry([]),
            config=make_config(tools=(), max_tokens=1000, keep_recent_tokens=1),
        )

        result = await loop.say("third question")

        assert result.stop_reason == "completed"
        assert result.output == "recovered"
        assert result.steps == 2

    asyncio.run(scenario())


def test_a_tool_turn_over_the_threshold_compacts_before_the_next_request(
    tmp_path: Path,
) -> None:
    """The check lives in `prepare_request`, so a turn with no request between
    its tool result and the next call still gets compacted in time."""

    async def scenario() -> None:
        store, record = await seeded(tmp_path, 1)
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
        loop = session_for(
            store,
            record,
            llm,
            tools=make_registry([]),
            config=make_config(
                tools=("echo",),
                context_window=150,
                reserve_tokens=0,
                keep_recent_tokens=1,
            ),
        )

        result = await loop.say("go")

        assert result.output == "done"
        sent = llm.requests[2]["messages"]
        assert isinstance(sent[1], CompactionSummaryMessage)

    asyncio.run(scenario())
