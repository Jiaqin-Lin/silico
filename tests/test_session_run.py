"""One run over a session file: stream, tools, limits, and endings."""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from app.agent.prompt import INVALID_BASE64
from app.agent.session import SessionBusy
from app.core.llm import ModelInfo
from app.core.messages import (
    Delta,
    ImageContent,
    ModelError,
    SystemMessage,
    TextContent,
    ThinkingContent,
    ToolCallContent,
    ToolResultMessage,
    Usage,
    UserMessage,
    content_text,
    is_aborted,
)
from app.llm import ConfigError, LLMConfig, ProviderConfig
from app.store import MessageEntry, ModelChangeEntry
from app.store.session_file import FileSessionStore
from tests.checks import assert_no_question_below_a_question
from tests.fakes import (
    FakeLLM,
    FixedClock,
    GatedLLM,
    StreamingFakeLLM,
    assistant,
    entries,
    file_store,
    make_config,
    make_registry,
    new_session,
    session_for,
)


def test_plain_answer_completes_and_writes_the_transcript(tmp_path: Path) -> None:
    async def scenario() -> None:
        events: list[Any] = []
        session, llm, store = await new_session(
            tmp_path,
            [
                assistant(
                    TextContent(text="hello"),
                    usage=Usage(input_tokens=3, output_tokens=2, total_tokens=5),
                )
            ],
            tools=make_registry([]),
            config=make_config(tools=(), max_steps=3),
        )
        session.subscribe(events.append)

        result = await session.say("hi")

        assert result.stop_reason == "completed"
        assert result.steps == 1
        assert result.output == "hello"
        assert result.usage.total_tokens == 5
        assert result.duration_ms > 0
        assert result.session_id == session.id

        # The system prompt comes from the config and goes first.
        sent = llm.requests[0]["messages"]
        assert sent[0].role == "system"
        assert sent[0].content == "You are a test agent."
        assert llm.requests[0]["tools"] == []

        path = await store.path(session.id)
        assert [entry.message.role for entry in path] == ["user", "assistant"]
        assert result.messages == [
            path[0].message,
            path[1].message,
        ]

        assert [type(event).__name__ for event in events] == [
            "AgentStart",
            "MessageStart",
            "MessageEnd",
            "TurnStart",
            "MessageStart",
            "MessageEnd",
            "TurnEnd",
            "AgentEnd",
        ]
        # The transcript is written before the window hears about the message.
        assert path[1].message is not None

    asyncio.run(scenario())


def test_a_prompt_stored_by_an_old_session_never_reaches_the_model(
    tmp_path: Path,
) -> None:
    """The request is built from the config; a stored prompt is only history."""

    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        # Files written before the prompt stopped being stored still hold one.
        # It stays on disk, because existing lines are never rewritten.
        await store.append(record.id, entries(SystemMessage(content="an older prompt")))
        await store.append(
            record.id,
            entries(
                UserMessage(content=[TextContent(text="old question")]),
                assistant(TextContent(text="old answer")),
            ),
        )

        llm = FakeLLM([assistant(TextContent(text="new answer"))])
        await session_for(
            store,
            record,
            llm,
            tools=make_registry([]),
            config=make_config(tools=()),
        ).say("new question")

        sent = llm.requests[0]["messages"]
        assert [message.role for message in sent] == [
            "system",
            "user",
            "assistant",
            "user",
        ]
        assert sent[0].content == "You are a test agent."
        # No second prompt was added, and the old one is not in the request.
        assert [entry.message.role for entry in await store.path(record.id)] == [
            "system",
            "user",
            "assistant",
            "user",
            "assistant",
        ]

    asyncio.run(scenario())


def test_streaming_answer_emits_deltas_between_start_and_end(tmp_path: Path) -> None:
    async def scenario() -> None:
        events: list[Any] = []
        llm = StreamingFakeLLM(
            [
                assistant(
                    ThinkingContent(thinking="let me think"), TextContent(text="hi")
                )
            ],
            [
                Delta(kind="thinking", text="let me "),
                Delta(kind="thinking", text="think"),
                Delta(kind="text", text="h"),
                Delta(kind="text", text="i"),
            ],
        )
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        session = session_for(
            store,
            record,
            llm,
            tools=make_registry([]),
            config=make_config(tools=()),
        )
        session.subscribe(events.append)

        result = await session.say("hi")

        assert result.output == "hi"
        types = [type(event).__name__ for event in events]
        first_delta = types.index("MessageUpdate")
        last_delta = len(types) - 1 - types[::-1].index("MessageUpdate")
        assert types[first_delta - 1] == "MessageStart"
        assert types[last_delta + 1] == "MessageEnd"

        deltas = [
            event.delta for event in events if type(event).__name__ == "MessageUpdate"
        ]
        assert [delta.kind for delta in deltas] == [
            "thinking",
            "thinking",
            "text",
            "text",
        ]
        assert "".join(delta.text for delta in deltas) == "let me thinkhi"

    asyncio.run(scenario())


def test_close_stops_forwarding_to_windows_and_keeps_writing_the_file(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        events: list[Any] = []
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        session = session_for(
            store,
            record,
            FakeLLM([assistant(TextContent(text="hello"))]),
            tools=make_registry([]),
            config=make_config(tools=()),
        )
        session.subscribe(events.append)

        await session.close()
        await session.say("hi")

        assert events == []
        stored = [
            entry.message
            for entry in await store.path(record.id)
            if entry.type == "message"
        ]
        assert [message.role for message in stored] == ["user", "assistant"]
        await store.close()

    asyncio.run(scenario())


def test_tool_call_runs_and_feeds_result_back(tmp_path: Path) -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        events: list[Any] = []
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        llm = FakeLLM(
            [
                assistant(
                    TextContent(text="checking"),
                    ToolCallContent(id="c1", name="echo", arguments={"text": "hi"}),
                    stop_reason="tool_use",
                ),
                assistant(TextContent(text="done")),
            ]
        )
        session = session_for(
            store,
            record,
            llm,
            tools=make_registry(recorder),
            config=make_config(),
        )
        session.subscribe(events.append)

        result = await session.say("use the tool")

        assert result.stop_reason == "completed"
        assert result.steps == 2
        assert result.output == "done"
        assert recorder == [{"tool": "echo", "text": "hi"}]

        # The second request carries the tool result.
        assert llm.requests[1]["messages"][-1].role == "toolResult"

        path = await store.path(record.id)
        assert [entry.message.role for entry in path] == [
            "user",
            "assistant",
            "toolResult",
            "assistant",
        ]
        tool_message = path[2].message
        assert isinstance(tool_message, ToolResultMessage)
        assert content_text(tool_message.content) == "echo: hi"
        assert tool_message.details == "echo: hi"
        assert tool_message.is_error is False

        # What the run reports is exactly what it wrote.
        assert [entry.message for entry in path] == result.messages

        types = [type(event).__name__ for event in events]
        assert types.count("ToolExecutionStart") == 1
        assert types.count("ToolExecutionEnd") == 1
        assert types.index("ToolExecutionStart") < types.index("ToolExecutionEnd")
        finished = next(
            event for event in events if type(event).__name__ == "ToolExecutionEnd"
        )
        assert finished.is_error is False
        assert finished.content == "echo: hi"

    asyncio.run(scenario())


def test_registered_but_unselected_tool_is_rejected(tmp_path: Path) -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        session, _, store = await new_session(
            tmp_path,
            [
                assistant(
                    ToolCallContent(id="c1", name="other", arguments={"text": "x"}),
                    stop_reason="tool_use",
                ),
                assistant(TextContent(text="ok")),
            ],
            tools=make_registry(recorder),
            config=make_config(tools=("echo",)),
        )

        result = await session.say("try other")

        assert result.stop_reason == "completed"
        assert recorder == []
        tool_message = (await store.path(session.id))[2].message
        assert isinstance(tool_message, ToolResultMessage)
        assert tool_message.is_error is True
        assert "unknown tool 'other'" in content_text(tool_message.content)

    asyncio.run(scenario())


def test_max_steps_stops_the_loop(tmp_path: Path) -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        reply = assistant(
            ToolCallContent(id="c1", name="echo", arguments={"text": "again"}),
            stop_reason="tool_use",
        )
        second = assistant(
            ToolCallContent(id="c2", name="echo", arguments={"text": "again"}),
            stop_reason="tool_use",
        )
        session, _, _ = await new_session(
            tmp_path,
            [reply, second],
            tools=make_registry(recorder),
            config=make_config(max_steps=2),
        )

        result = await session.say("loop")

        assert result.stop_reason == "max_steps"
        assert result.steps == 2
        assert len(recorder) == 2

    asyncio.run(scenario())


def test_an_answer_at_the_step_limit_completes(tmp_path: Path) -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        session, _, _ = await new_session(
            tmp_path,
            [
                assistant(
                    ToolCallContent(id="c1", name="echo", arguments={"text": "one"}),
                    stop_reason="tool_use",
                ),
                assistant(TextContent(text="done")),
            ],
            tools=make_registry(recorder),
            config=make_config(max_steps=2),
        )

        result = await session.say("go")

        # The limit bounds tool rounds, not answers: an answer that lands on
        # the last allowed step still counts as finished.
        assert result.stop_reason == "completed"
        assert result.steps == 2
        assert result.output == "done"

    asyncio.run(scenario())


def test_model_error_fails_the_run(tmp_path: Path) -> None:
    async def scenario() -> None:
        session, _, store = await new_session(
            tmp_path,
            [assistant(stop_reason="error", error_message="provider exploded")],
            tools=make_registry([]),
            config=make_config(),
        )

        result = await session.say("hi")

        assert result.stop_reason == "error"
        assert result.error_message == "provider exploded"

        # The failed assistant message is still stored for inspection.
        path = await store.path(session.id)
        assert [entry.message.role for entry in path] == ["user", "assistant"]

    asyncio.run(scenario())


def test_an_error_without_a_reason_still_reports_one(tmp_path: Path) -> None:
    async def scenario() -> None:
        session, _, _ = await new_session(
            tmp_path,
            [assistant(stop_reason="error")],
            tools=make_registry([]),
            config=make_config(),
        )

        result = await session.say("hi")

        assert result.stop_reason == "error"
        assert result.error_message == "model request failed"

    asyncio.run(scenario())


def test_truncated_reply_does_not_execute_tool_calls(tmp_path: Path) -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        session, _, store = await new_session(
            tmp_path,
            [
                assistant(
                    ToolCallContent(id="c1", name="echo", arguments={"text": "cut"}),
                    stop_reason="length",
                ),
                assistant(TextContent(text="retried")),
            ],
            tools=make_registry(recorder),
            config=make_config(),
        )

        result = await session.say("truncate")

        assert result.stop_reason == "completed"
        assert recorder == []
        tool_message = (await store.path(session.id))[2].message
        assert isinstance(tool_message, ToolResultMessage)
        assert tool_message.is_error is True
        assert "output token limit" in content_text(tool_message.content)

    asyncio.run(scenario())


def test_bad_tool_arguments_are_reported_without_running(tmp_path: Path) -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        session, _, store = await new_session(
            tmp_path,
            [
                assistant(
                    ToolCallContent(
                        id="c1",
                        name="echo",
                        arguments={},
                        arguments_error="bad json",
                    ),
                    stop_reason="tool_use",
                ),
                assistant(TextContent(text="ok")),
            ],
            tools=make_registry(recorder),
            config=make_config(),
        )

        result = await session.say("bad args")

        assert result.stop_reason == "completed"
        assert recorder == []
        tool_message = (await store.path(session.id))[2].message
        assert isinstance(tool_message, ToolResultMessage)
        assert tool_message.is_error is True
        assert "bad json" in content_text(tool_message.content)

    asyncio.run(scenario())


def test_cancellation_stores_an_aborted_answer(tmp_path: Path) -> None:
    async def scenario() -> None:
        started = asyncio.Event()

        class SlowLLM:
            model = "test-model"

            async def __call__(self, request: Any, *, on_delta: Any = None):
                started.set()
                await asyncio.sleep(10)
                raise AssertionError("unreachable")

        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        session = session_for(
            store,
            record,
            SlowLLM(),
            tools=make_registry([]),
            config=make_config(tools=()),
        )

        task = asyncio.create_task(session.say("slow"))
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        stored = [
            entry.message
            for entry in await store.path(record.id)
            if entry.type == "message"
        ]
        assert [message.role for message in stored] == ["user", "assistant"]
        assert is_aborted(stored[-1])
        assert stored[-1].content == []

    asyncio.run(scenario())


def test_cancellation_keeps_the_part_of_the_answer_that_arrived(tmp_path: Path) -> None:
    async def scenario() -> None:
        started = asyncio.Event()

        class HalfThenStuck:
            model = "test-model"

            async def __call__(self, request: Any, *, on_delta: Any = None):
                await on_delta(Delta(kind="thinking", text="I have a tool"))
                await on_delta(Delta(kind="text", text="Let me check"))
                await on_delta(Delta(kind="text", text=" the clock."))
                started.set()
                await asyncio.sleep(10)
                raise AssertionError("unreachable")

        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        session = session_for(
            store,
            record,
            HalfThenStuck(),
            tools=make_registry([]),
            config=make_config(tools=()),
        )

        task = asyncio.create_task(session.say("what time is it"))
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # What the user saw on screen is still there.
        stored = [entry.message for entry in await store.path(record.id)]
        assert stored[-1].text == "Let me check the clock."
        assert stored[-1].thinking == "I have a tool"
        assert is_aborted(stored[-1])

    asyncio.run(scenario())


def test_the_turn_after_a_cancellation_merges_the_questions(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        started = asyncio.Event()

        class HalfThenStuck:
            model = "test-model"

            async def __call__(self, request: Any, *, on_delta: Any = None):
                await on_delta(Delta(kind="text", text="half an ans"))
                started.set()
                await asyncio.sleep(10)
                raise AssertionError("unreachable")

        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        interrupted = session_for(
            store,
            record,
            HalfThenStuck(),
            tools=make_registry([]),
            config=make_config(tools=()),
        )
        task = asyncio.create_task(interrupted.say("first"))
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        llm = FakeLLM([assistant(TextContent(text="second answer"))])
        await session_for(
            store,
            record,
            llm,
            tools=make_registry([]),
            config=make_config(tools=()),
        ).say("second")

        # The second question follows the aborted answer, not the first
        # question. The model reads the two questions as one message.
        path = await store.path(record.id)
        assert [entry.message.role for entry in path] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert is_aborted(path[1].message)
        assert path[3].message.text == "second answer"
        sent = llm.requests[0]["messages"]
        assert [message.role for message in sent] == ["system", "user"]
        assert content_text(sent[1].content) == "first\n\nsecond"

        await assert_no_question_below_a_question(store, record.id)

    asyncio.run(scenario())


def test_failed_run_keeps_the_provider_detail(tmp_path: Path) -> None:
    async def scenario() -> None:
        detail = ModelError(
            type="RateLimitError",
            message="slow down",
            provider="deepseek",
            status_code=429,
            body='{"error": "rate"}',
        )
        session, _, store = await new_session(
            tmp_path,
            [
                assistant(
                    stop_reason="error",
                    error_message="RateLimitError: slow down",
                    error=detail,
                )
            ],
            tools=make_registry([]),
            config=make_config(),
        )

        result = await session.say("hi")

        assert result.error_message == "RateLimitError: slow down"
        stored = [entry.message for entry in await store.path(session.id)]
        assert stored[-1].error is not None
        assert stored[-1].error.status_code == 429

    asyncio.run(scenario())


def test_a_round_cut_off_before_its_tools_does_not_hide_later_turns(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        await store.append(
            record.id, entries(UserMessage(content=[TextContent(text="do it")]))
        )
        # What a run cancelled mid-tool leaves behind: a call with no result.
        await store.append(
            record.id,
            entries(
                assistant(
                    ToolCallContent(id="c1", name="echo", arguments={"text": "hi"}),
                    stop_reason="tool_use",
                )
            ),
        )
        # The conversation moved on, so the cut-off round is no longer the tail.
        await store.append(
            record.id, entries(UserMessage(content=[TextContent(text="again")]))
        )
        await store.append(record.id, entries(assistant(TextContent(text="ok"))))

        llm = FakeLLM([assistant(TextContent(text="third answer"))])
        await session_for(
            store,
            record,
            llm,
            tools=make_registry([]),
            config=make_config(),
        ).say("third")

        # The unanswered round is dropped whole; the questions around it are
        # still read, merged into one because they are now adjacent.
        sent = llm.requests[0]["messages"]
        assert [message.role for message in sent] == [
            "system",
            "user",
            "assistant",
            "user",
        ]
        assert content_text(sent[1].content) == "do it\n\nagain"
        assert sent[2].text == "ok"
        assert content_text(sent[3].content) == "third"

    asyncio.run(scenario())


def test_a_partly_answered_tool_round_is_dropped_whole(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        await store.append(
            record.id, entries(UserMessage(content=[TextContent(text="do both")]))
        )
        await store.append(
            record.id,
            entries(
                assistant(
                    ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
                    ToolCallContent(id="c2", name="echo", arguments={"text": "b"}),
                    stop_reason="tool_use",
                )
            ),
        )
        # Cancelled after the first result landed: c2 will never have one.
        await store.append(
            record.id,
            entries(
                ToolResultMessage(
                    tool_call_id="c1", tool_name="echo", content=[TextContent(text="a")]
                )
            ),
        )
        await store.append(
            record.id, entries(UserMessage(content=[TextContent(text="next")]))
        )
        await store.append(record.id, entries(assistant(TextContent(text="after"))))

        llm = FakeLLM([assistant(TextContent(text="third"))])
        await session_for(
            store,
            record,
            llm,
            tools=make_registry([]),
            config=make_config(),
        ).say("third")

        # The whole round goes -- including the result that landed -- so the
        # model never sees half a tool call. The two questions become adjacent
        # and are merged.
        sent = llm.requests[0]["messages"]
        assert [message.role for message in sent] == [
            "system",
            "user",
            "assistant",
            "user",
        ]
        assert content_text(sent[1].content) == "do both\n\nnext"
        assert sent[2].text == "after"
        assert content_text(sent[3].content) == "third"

    asyncio.run(scenario())


def test_a_store_failure_ends_the_run_and_still_raises(tmp_path: Path) -> None:
    class BrokenStore(FileSessionStore):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.appends = 0

        async def append(self, session_id, entries):
            self.appends += 1
            if self.appends == 2:
                raise RuntimeError("disk on fire")
            return await super().append(session_id, entries)

    async def scenario() -> None:
        store = BrokenStore(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        session = session_for(
            store,
            record,
            FakeLLM([assistant(TextContent(text="hello"))]),
            tools=make_registry([]),
            config=make_config(tools=()),
        )

        with pytest.raises(RuntimeError, match="disk on fire"):
            await session.say("hi")

        # The question is on disk; the answer that could not be written is not.
        await store.close()
        normal = file_store(tmp_path / "sessions", ids=store._ids)
        reopened = await normal.find(cwd=str(tmp_path), session_id=record.id)
        assert reopened is not None
        path = await normal.path(record.id)
        assert [entry.message.role for entry in path] == ["user"]
        files = list((tmp_path / "sessions").rglob("*.jsonl"))
        assert files[0].read_bytes().endswith(b"\n")

    asyncio.run(scenario())


def test_a_reopened_session_keeps_the_model_chosen_earlier(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        llm = FakeLLM(
            [assistant(TextContent(text="one")), assistant(TextContent(text="two"))]
        )

        first = session_for(store, record, llm, config=make_config(tools=()))
        await first.say("hi")
        await first.set_model("switched-model")

        reopened = session_for(store, record, llm, config=make_config(tools=()))
        await reopened.say("again")

        assert [request["model"] for request in llm.requests] == [
            "fake-model",
            "switched-model",
        ]

    asyncio.run(scenario())


@pytest.mark.parametrize("echoed", ["fake", "other/echoed"])
def test_an_answer_model_does_not_change_the_session_model(
    tmp_path: Path, echoed: str
) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        first = assistant(TextContent(text="one")).model_copy(update={"model": echoed})
        llm = FakeLLM([first, assistant(TextContent(text="two"))])
        llm.model = "fake/configured"
        session = session_for(store, record, llm, config=make_config(tools=()))

        await session.say("hi")
        stats = await session.context_stats()
        await session.say("again")

        # Providers echo their own id ("deepseek-flash" for
        # "deepseek/deepseek-flash"); only a model_change entry may replace
        # the configured model.
        assert stats.model == "fake/configured"
        assert [request["model"] for request in llm.requests] == [
            "fake/configured",
            "fake/configured",
        ]

    asyncio.run(scenario())


def test_set_model_affects_the_running_run_at_its_next_request(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        llm = GatedLLM(
            [
                assistant(
                    ToolCallContent(id="c1", name="echo", arguments={"text": "hi"}),
                    stop_reason="tool_use",
                ),
                assistant(TextContent(text="done")),
            ],
            started,
            release,
        )
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        session = session_for(
            store,
            record,
            llm,
            tools=make_registry([]),
            config=make_config(tools=("echo",)),
        )

        run = asyncio.create_task(session.say("go"))
        await started.wait()
        await session.set_model("switched-model")
        release.set()
        await run

        assert [request["model"] for request in llm.requests][-1] == "switched-model"

    asyncio.run(scenario())


def test_say_twice_at_once_is_busy_until_the_first_finishes(tmp_path: Path) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        llm = GatedLLM(
            [assistant(TextContent(text="one")), assistant(TextContent(text="two"))],
            started,
            release,
        )
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        session = session_for(
            store,
            record,
            llm,
            tools=make_registry([]),
            config=make_config(tools=()),
        )

        first = asyncio.create_task(session.say("first"))
        await started.wait()

        with pytest.raises(SessionBusy, match="already running"):
            await session.say("second")

        release.set()
        assert (await first).output == "one"

        second = await session.say("second")
        assert second.output == "two"

    asyncio.run(scenario())


def test_a_run_over_a_file_whose_clock_moved_uses_the_later_stamp(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        clock = FixedClock()
        session, _, store = await new_session(
            tmp_path,
            [assistant(TextContent(text="hello"))],
            tools=make_registry([]),
            clock=clock,
            config=make_config(tools=()),
        )
        clock.advance(60)

        await session.say("hi")

        path = await store.path(session.id)
        assert path[-1].timestamp == clock.now()

    asyncio.run(scenario())


def _png_image() -> ImageContent:
    buffer = BytesIO()
    Image.new("RGB", (8, 8), "red").save(buffer, format="PNG")
    return ImageContent(
        data=base64.b64encode(buffer.getvalue()).decode("ascii"),
        mime_type="image/png",
    )


def test_say_stores_the_image_on_the_user_message(tmp_path: Path) -> None:
    async def scenario() -> None:
        session, llm, store = await new_session(
            tmp_path,
            [assistant(TextContent(text="seen"))],
            tools=make_registry([]),
            config=make_config(tools=()),
        )

        await session.say("look", images=[_png_image()])

        path = await store.path(session.id)
        user = next(
            entry.message
            for entry in path
            if isinstance(entry, MessageEntry)
            and isinstance(entry.message, UserMessage)
        )
        assert [block.type for block in user.content] == ["text", "image"]
        assert user.content[1].mime_type == "image/png"

        sent = next(
            message for message in llm.requests[0]["messages"] if message.role == "user"
        )
        assert [block.type for block in sent.content] == ["text", "image"]

    asyncio.run(scenario())


def test_an_invalid_image_becomes_a_text_hint(tmp_path: Path) -> None:
    async def scenario() -> None:
        session, _, store = await new_session(
            tmp_path,
            [assistant(TextContent(text="seen"))],
            tools=make_registry([]),
            config=make_config(tools=()),
        )
        broken = ImageContent(data="not base64!!", mime_type="image/png")

        await session.say("look", images=[broken])

        path = await store.path(session.id)
        user = next(
            entry.message
            for entry in path
            if isinstance(entry, MessageEntry)
            and isinstance(entry.message, UserMessage)
        )
        assert INVALID_BASE64 in content_text(user.content)
        assert content_text(user.content).startswith("look")

    asyncio.run(scenario())


def test_set_model_refuses_a_model_outside_the_catalog(tmp_path: Path) -> None:
    async def scenario() -> None:
        catalog = LLMConfig(
            model="fake/known",
            providers={"fake": ProviderConfig(name="fake", requires_key=False)},
            models={"fake/known": ModelInfo(input=("text",))},
        )
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        session = session_for(
            store,
            record,
            FakeLLM([assistant(TextContent(text="hello"))]),
            config=make_config(tools=()),
            models=catalog,
        )

        await session.set_model("fake/known")
        assert [
            entry.model
            for entry in await store.path(record.id)
            if isinstance(entry, ModelChangeEntry)
        ] == ["fake/known"]

        with pytest.raises(ConfigError, match="not in the models file"):
            await session.set_model("fake/unknown")
        assert [
            entry.model
            for entry in await store.path(record.id)
            if isinstance(entry, ModelChangeEntry)
        ] == ["fake/known"]

    asyncio.run(scenario())
