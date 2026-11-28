"""Compaction: what is summarized, when, and what the model sees afterwards."""

from __future__ import annotations

import asyncio

import pytest

from app.agent.compaction import (
    CompactionError,
    NothingToCompact,
    Preparation,
    is_context_overflow,
    needs_recovery,
    prepare,
    summarize,
)
from app.agent.session import AgentSession, SessionBusy
from app.core.messages import (
    AssistantMessage,
    CompactionSummaryMessage,
    SystemMessage,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from app.llm.convert import to_openai_messages
from app.store import RunEvent, project
from tests.fakes import (
    FakeLLM,
    GatedLLM,
    InMemorySessionStore,
    assistant,
    make_bus,
    make_profile,
    make_registry,
)

SUMMARY = "## Goal\nShip the thing."


def big(text: str) -> AssistantMessage:
    return assistant(TextContent(text=text), usage=Usage(total_tokens=100))


async def seed(store: InMemorySessionStore, turns: int, chars: int = 350) -> None:
    await store.ensure("s1", agent="tester")
    for index in range(turns):
        await store.append(
            "s1",
            [UserMessage(content=f"question {index}"), big("a" * chars)],
        )


def loop_for(
    store: InMemorySessionStore,
    replies: list[AssistantMessage],
    events: list[RunEvent] | None = None,
) -> tuple[AgentSession, FakeLLM]:
    llm = FakeLLM(replies)
    return (
        AgentSession(
            stream_fn=llm,
            tools=make_registry([]),
            events=make_bus(events if events is not None else []),
            store=store,
        ),
        llm,
    )


def test_the_cut_keeps_the_newest_turns_that_fit() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=5)
        path = await store.path("s1")

        preparation = prepare(path, keep_recent_tokens=250)

        assert preparation is not None
        assert preparation.first_kept_entry_id == path[6].id
        assert [message.role for message in preparation.messages] == [
            "user",
            "assistant",
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert preparation.previous_summary is None
        assert preparation.tokens_before == 515

    asyncio.run(scenario())


def test_a_session_that_fits_has_nothing_to_compact() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=2)
        path = await store.path("s1")

        assert prepare(path, keep_recent_tokens=20_000) is None

    asyncio.run(scenario())


def test_a_second_compaction_starts_after_the_previous_summary() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=5)
        first = prepare(await store.path("s1"), keep_recent_tokens=250)
        assert first is not None
        await store.append(
            "s1",
            [
                CompactionSummaryMessage(
                    summary=SUMMARY,
                    tokens_before=first.tokens_before,
                    first_kept_entry_id=first.first_kept_entry_id,
                )
            ],
            ids=["c1"],
        )

        second = prepare(await store.path("s1"), keep_recent_tokens=1)

        assert second is not None
        assert second.previous_summary == SUMMARY
        assert [message.role for message in second.messages] == [
            "user",
            "assistant",
        ]
        assert second.first_kept_entry_id != first.first_kept_entry_id

    asyncio.run(scenario())


def test_projection_replaces_the_summarized_part() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=2)
        path = await store.path("s1")
        await store.append(
            "s1",
            [
                CompactionSummaryMessage(
                    summary=SUMMARY,
                    tokens_before=10,
                    first_kept_entry_id=path[2].id,
                )
            ],
            ids=["c1"],
        )

        messages = project(await store.path("s1"))

        assert [message.role for message in messages] == [
            "compactionSummary",
            "user",
            "assistant",
        ]
        assert messages[0].summary == SUMMARY

    asyncio.run(scenario())


def test_a_summary_reaches_the_model_as_a_user_message() -> None:
    summary = CompactionSummaryMessage(
        summary=SUMMARY, tokens_before=10, first_kept_entry_id="u1"
    )

    converted = to_openai_messages([SystemMessage(content="prompt"), summary])

    assert converted[1]["role"] == "user"
    assert "compacted into the following summary" in converted[1]["content"]
    assert "<summary>" in converted[1]["content"]
    assert SUMMARY in converted[1]["content"]


def test_the_summary_prompt_serializes_the_conversation() -> None:
    async def scenario() -> None:
        preparation = Preparation(
            messages=[
                UserMessage(content="read the file"),
                AssistantMessage(
                    content=[
                        TextContent(text="reading"),
                        ToolCallContent(id="c1", name="read", arguments={"path": "a"}),
                    ],
                    model="m",
                ),
                ToolResultMessage(
                    tool_call_id="c1", tool_name="read", content="x" * 2500
                ),
            ],
            first_kept_entry_id="u1",
            previous_summary=None,
            tokens_before=10,
        )
        llm = FakeLLM([assistant(TextContent(text=SUMMARY))])

        await summarize(llm, preparation)

        request = llm.requests[0]
        assert request["tools"] is None
        assert request["messages"][0].role == "system"
        assert "summarization assistant" in request["messages"][0].content
        prompt = request["messages"][1].content
        assert "<conversation>" in prompt
        assert "[User]: read the file" in prompt
        assert '[Assistant tool calls]: read(path="a")' in prompt
        assert "more characters truncated" in prompt
        assert "<previous-summary>" not in prompt
        assert "Additional focus" not in prompt

    asyncio.run(scenario())


def test_custom_instructions_focus_an_update() -> None:
    async def scenario() -> None:
        preparation = Preparation(
            messages=[UserMessage(content="hello")],
            first_kept_entry_id="u1",
            previous_summary=SUMMARY,
            tokens_before=10,
        )
        llm = FakeLLM([assistant(TextContent(text="## Goal\nstill shipping"))])

        await summarize(llm, preparation, instructions="the failing tests")

        prompt = llm.requests[0]["messages"][1].content
        assert "<previous-summary>" in prompt
        assert "PRESERVE all existing information" in prompt
        assert prompt.endswith("Additional focus: the failing tests")

    asyncio.run(scenario())


def test_manual_compaction_writes_a_summary_entry() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=4)
        loop, llm = loop_for(store, [assistant(TextContent(text=SUMMARY))])
        profile = make_profile(tools=(), keep_recent_tokens=250)

        result = await loop.compact(
            session_id="s1", profile=profile, instructions="the open questions"
        )

        prompt = llm.requests[0]["messages"][1].content
        assert prompt.endswith("Additional focus: the open questions")
        path = await store.path("s1")
        entry = path[-1]
        assert isinstance(entry.message, CompactionSummaryMessage)
        assert entry.id == result.entry_id
        assert entry.message.summary == SUMMARY
        assert entry.message.first_kept_entry_id in {item.id for item in path}
        assert entry.message.tokens_before == result.tokens_before == 412
        assert result.tokens_after < result.tokens_before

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
        conversation = AgentSession(
            stream_fn=llm,
            tools=make_registry([]),
            events=make_bus([]),
            store=store,
        )
        profile = make_profile(tools=(), keep_recent_tokens=250)

        run = asyncio.create_task(
            conversation.say(session_id="s1", text="go", profile=profile)
        )
        await started.wait()

        with pytest.raises(SessionBusy):
            await conversation.compact(session_id="s1", profile=profile)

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
                profile=make_profile(tools=(), keep_recent_tokens=20_000),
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
                profile=make_profile(tools=(), keep_recent_tokens=250),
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
        conversation = AgentSession(
            stream_fn=llm,
            tools=make_registry([]),
            events=make_bus([]),
            store=store,
        )
        profile = make_profile(tools=(), keep_recent_tokens=250)

        await conversation.compact(session_id="s1", profile=profile)
        result = await conversation.say(
            session_id="s1", text="carry on", profile=profile
        )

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
        loop = AgentSession(
            stream_fn=llm,
            tools=make_registry([]),
            events=make_bus(events),
            store=store,
        )
        profile = make_profile(
            tools=(),
            context_window=20,
            reserve_tokens=0,
            keep_recent_tokens=1,
        )

        result = await loop.run(
            session_id="s1", user_input="third question", profile=profile
        )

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
            loop = AgentSession(
                stream_fn=llm,
                tools=make_registry([]),
                events=make_bus([]),
                store=store,
            )
            profile = make_profile(
                tools=(),
                context_window=10_000,
                reserve_tokens=reserve,
                keep_recent_tokens=1,
            )

            await loop.run(
                session_id="s1", user_input="third question", profile=profile
            )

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
        loop = AgentSession(
            stream_fn=llm,
            tools=make_registry([]),
            events=make_bus(events),
            store=store,
        )
        profile = make_profile(tools=(), keep_recent_tokens=1)

        result = await loop.run(
            session_id="s1", user_input="third question", profile=profile
        )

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
        loop = AgentSession(
            stream_fn=llm,
            tools=make_registry([]),
            events=make_bus(events),
            store=store,
        )
        profile = make_profile(tools=(), keep_recent_tokens=1)

        result = await loop.run(
            session_id="s1", user_input="third question", profile=profile
        )

        assert result.stop_reason == "error"
        assert "91000 tokens" in result.error_message
        assert [event.type for event in events].count("compaction_start") == 1
        assert [event.type for event in events].count("run_failed") == 1

    asyncio.run(scenario())


def test_a_length_stop_below_the_output_limit_needs_recovery() -> None:
    truncated = assistant(
        stop_reason="length", usage=Usage(output_tokens=10)
    )
    at_limit = assistant(stop_reason="length", usage=Usage(output_tokens=100))
    with_calls = assistant(
        ToolCallContent(id="c1", name="echo", arguments={"text": "x"}),
        stop_reason="length",
        usage=Usage(output_tokens=10),
    )

    assert needs_recovery(truncated, 100) is True
    assert needs_recovery(at_limit, 100) is False
    assert needs_recovery(with_calls, 100) is False
    assert needs_recovery(assistant(TextContent(text="fine")), 100) is False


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
        loop = AgentSession(
            stream_fn=llm,
            tools=make_registry([]),
            events=make_bus([]),
            store=store,
        )
        profile = make_profile(tools=(), max_tokens=1000, keep_recent_tokens=1)

        result = await loop.run(
            session_id="s1", user_input="third question", profile=profile
        )

        assert result.stop_reason == "completed"
        assert result.output == "recovered"
        assert result.steps == 2

    asyncio.run(scenario())


def test_overflow_and_rate_limit_are_told_apart() -> None:
    assert is_context_overflow(
        assistant(
            stop_reason="error",
            error_message="Your input exceeds the context window of this model",
        )
    )
    assert is_context_overflow(
        assistant(
            stop_reason="error",
            error_message="context_length_exceeded: too many tokens",
        )
    )
    assert not is_context_overflow(
        assistant(
            stop_reason="error",
            error_message="Rate limit reached: too many tokens per minute",
        )
    )
    assert not is_context_overflow(assistant(stop_reason="error"))
    assert not is_context_overflow(assistant(TextContent(text="fine")))
