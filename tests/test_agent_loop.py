import asyncio
from typing import Any

import pytest

from app.agent.loop import AgentLoop
from app.core.messages import (
    AssistantMessage,
    Delta,
    ModelError,
    TextContent,
    ThinkingContent,
    ToolCallContent,
    ToolResultMessage,
    Usage,
    UserMessage,
    is_aborted,
)
from app.core.tools import ToolRegistry
from app.store import RunEvent
from tests.checks import assert_no_question_below_a_question
from tests.fakes import (
    FakeLLM,
    InMemorySessionStore,
    StreamingFakeLLM,
    assistant,
    make_bus,
    make_profile,
    make_registry,
)


def test_plain_answer_completes() -> None:
    async def scenario() -> None:
        events: list[RunEvent] = []
        store = InMemorySessionStore()
        llm = FakeLLM(
            [
                assistant(
                    TextContent(text="hello"),
                    usage=Usage(
                        input_tokens=3,
                        output_tokens=2,
                        total_tokens=5,
                    ),
                )
            ]
        )
        loop = AgentLoop(
            llm=llm,
            tools=make_registry([]),
            events=make_bus(events),
            store=store,
        )

        result = await loop.run(
            session_id="s1",
            user_input="hi",
            profile=make_profile(tools=(), max_steps=3),
        )

        assert result.stop_reason == "completed"
        assert result.steps == 1
        assert result.output == "hello"
        assert result.usage.total_tokens == 5
        assert result.duration_ms > 0
        assert result.session_id == "s1"

        # The system prompt comes from the profile and goes first.
        sent = llm.requests[0]["messages"]
        assert sent[0].role == "system"
        assert sent[0].content == "You are a test agent."
        assert llm.requests[0]["tools"] == []

        stored = await store.messages("s1")
        assert [message.role for message in stored] == ["user", "assistant"]

        assert [event.type for event in events] == [
            "run_started",
            "message_start",
            "message_end",
            "turn_start",
            "message_start",
            "message_end",
            "turn_end",
            "run_finished",
        ]
        # Every event belongs to the session and the run, and is numbered in
        # order inside that run.
        assert {event.session_id for event in events} == {"s1"}
        assert {event.run_id for event in events} == {result.run_id}
        assert [event.seq for event in events] == list(range(1, len(events) + 1))

        # The run records what it asked for, not just what came back.
        request = events[0].payload["request"]
        assert request["system_prompt"] == "You are a test agent."
        assert request["tools"] == []

        # A message_end names an entry that is really stored.
        entries = await store.path("s1")
        assert [entry.id for entry in entries] == [
            event.payload["message_id"]
            for event in events
            if event.type == "message_end"
        ]
        assert [entry.message.role for entry in entries] == ["user", "assistant"]

    asyncio.run(scenario())


def test_streaming_answer_emits_deltas_between_start_and_end() -> None:
    async def scenario() -> None:
        events: list[RunEvent] = []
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
        loop = AgentLoop(
            llm=llm,
            tools=make_registry([]),
            events=make_bus(events),
            store=InMemorySessionStore(),
        )

        result = await loop.run(
            session_id="s1",
            user_input="hi",
            profile=make_profile(tools=()),
        )

        assert result.output == "hi"
        types = [event.type for event in events]
        first_delta = types.index("message_delta")
        last_delta = len(types) - 1 - types[::-1].index("message_delta")
        assert types[first_delta - 1] == "message_start"
        assert types[last_delta + 1] == "message_end"

        deltas = [event.payload for event in events if event.type == "message_delta"]
        assert [delta["kind"] for delta in deltas] == [
            "thinking",
            "thinking",
            "text",
            "text",
        ]
        assert "".join(delta["delta"] for delta in deltas) == "let me thinkhi"

        # The started message is empty; the ended one is complete.
        started = events[types.index("message_start", 3)].payload["message"]
        ended = events[types.index("message_end", 3)].payload["message"]
        assert started["content"] == []
        assert [block["type"] for block in ended["content"]] == ["thinking", "text"]
        assert ended["content"][0]["thinking"] == "let me think"

    asyncio.run(scenario())


def test_tool_call_runs_and_feeds_result_back() -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        events: list[RunEvent] = []
        store = InMemorySessionStore()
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
        loop = AgentLoop(
            llm=llm,
            tools=make_registry(recorder),
            events=make_bus(events),
            store=store,
        )

        result = await loop.run(
            session_id="s1",
            user_input="use the tool",
            profile=make_profile(),
        )

        assert result.stop_reason == "completed"
        assert result.steps == 2
        assert result.output == "done"
        assert recorder == [{"tool": "echo", "text": "hi"}]

        # The second request carries the tool result.
        assert llm.requests[1]["messages"][-1].role == "toolResult"

        stored = await store.messages("s1")
        assert [message.role for message in stored] == [
            "user",
            "assistant",
            "toolResult",
            "assistant",
        ]
        tool_message = stored[2]
        assert tool_message.content == "echo: hi"
        assert tool_message.details == "echo: hi"
        assert tool_message.is_error is False

        types = [event.type for event in events]
        assert types.count("tool_started") == 1
        assert types.count("tool_finished") == 1
        assert types.index("tool_started") < types.index("tool_finished")
        tool_finished = next(event for event in events if event.type == "tool_finished")
        assert tool_finished.payload["is_error"] is False
        assert tool_finished.payload["content"] == "echo: hi"

        # The tool result is stored before it is announced, and the event points
        # at the entry, not at a copy of the content.
        entries = await store.path("s1")
        assert tool_finished.payload["message_id"] in [entry.id for entry in entries]
        assert tool_finished.payload["tool_call_id"] == "c1"
        assert tool_finished.payload["step"] == 1

    asyncio.run(scenario())


def test_registered_but_unselected_tool_is_rejected() -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        store = InMemorySessionStore()
        llm = FakeLLM(
            [
                assistant(
                    ToolCallContent(id="c1", name="other", arguments={"text": "x"}),
                    stop_reason="tool_use",
                ),
                assistant(TextContent(text="ok")),
            ]
        )
        loop = AgentLoop(
            llm=llm,
            tools=make_registry(recorder),
            events=make_bus([]),
            store=store,
        )

        result = await loop.run(
            session_id="s1",
            user_input="try other",
            profile=make_profile(tools=("echo",)),
        )

        assert result.stop_reason == "completed"
        assert recorder == []
        stored = await store.messages("s1")
        tool_message = stored[2]
        assert tool_message.is_error is True
        assert "unknown tool 'other'" in tool_message.content

    asyncio.run(scenario())


def test_max_steps_stops_the_loop() -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        reply = assistant(
            ToolCallContent(id="c1", name="echo", arguments={"text": "again"}),
            stop_reason="tool_use",
        )
        llm = FakeLLM([reply, reply])
        loop = AgentLoop(
            llm=llm,
            tools=make_registry(recorder),
            events=make_bus([]),
            store=InMemorySessionStore(),
        )

        result = await loop.run(
            session_id="s1",
            user_input="loop",
            profile=make_profile(max_steps=2),
        )

        assert result.stop_reason == "max_steps"
        assert result.steps == 2
        assert len(recorder) == 2

    asyncio.run(scenario())


def test_model_error_fails_the_run() -> None:
    async def scenario() -> None:
        events: list[RunEvent] = []
        store = InMemorySessionStore()
        llm = FakeLLM(
            [
                assistant(
                    stop_reason="error",
                    error_message="provider exploded",
                )
            ]
        )
        loop = AgentLoop(
            llm=llm,
            tools=make_registry([]),
            events=make_bus(events),
            store=store,
        )

        result = await loop.run(
            session_id="s1",
            user_input="hi",
            profile=make_profile(),
        )

        assert result.stop_reason == "error"
        assert result.error_message == "provider exploded"
        assert events[-1].type == "run_failed"
        assert events[-1].payload["error_message"] == "provider exploded"
        assert events[-1].payload["error"] is None

        # The failed assistant message is still stored for inspection.
        stored = await store.messages("s1")
        assert [message.role for message in stored] == ["user", "assistant"]

    asyncio.run(scenario())


def test_truncated_reply_does_not_execute_tool_calls() -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        events: list[RunEvent] = []
        store = InMemorySessionStore()
        llm = FakeLLM(
            [
                assistant(
                    ToolCallContent(id="c1", name="echo", arguments={"text": "cut"}),
                    stop_reason="length",
                ),
                assistant(TextContent(text="retried")),
            ]
        )
        loop = AgentLoop(
            llm=llm,
            tools=make_registry(recorder),
            events=make_bus(events),
            store=store,
        )

        result = await loop.run(
            session_id="s1",
            user_input="truncate",
            profile=make_profile(),
        )

        assert result.stop_reason == "completed"
        assert recorder == []
        stored = await store.messages("s1")
        tool_message = stored[2]
        assert tool_message.is_error is True
        assert "output token limit" in tool_message.content

        # The call that was skipped is still announced as finished, with the
        # reason the model will see.
        tool_finished = next(event for event in events if event.type == "tool_finished")
        assert tool_finished.payload["is_error"] is True

    asyncio.run(scenario())


def test_bad_tool_arguments_are_reported_without_running() -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        store = InMemorySessionStore()
        llm = FakeLLM(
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
            ]
        )
        loop = AgentLoop(
            llm=llm,
            tools=make_registry(recorder),
            events=make_bus([]),
            store=store,
        )

        result = await loop.run(
            session_id="s1",
            user_input="bad args",
            profile=make_profile(),
        )

        assert result.stop_reason == "completed"
        assert recorder == []
        stored = await store.messages("s1")
        assert stored[2].is_error is True
        assert "bad json" in stored[2].content

    asyncio.run(scenario())


def test_cancellation_emits_terminal_event_and_propagates() -> None:
    async def scenario() -> None:
        events: list[RunEvent] = []
        started = asyncio.Event()

        class SlowLLM:
            model = "test-model"

            async def complete(
                self,
                messages: list[Any],
                tools: list[Any] | None = None,
                **kwargs: Any,
            ) -> AssistantMessage:
                started.set()
                await asyncio.sleep(10)
                raise AssertionError("unreachable")

        store = InMemorySessionStore()
        loop = AgentLoop(
            llm=SlowLLM(),
            tools=ToolRegistry(),
            events=make_bus(events),
            store=store,
        )
        task = asyncio.create_task(
            loop.run(
                session_id="s1",
                user_input="slow",
                profile=make_profile(tools=()),
            )
        )

        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert events[-1].type == "run_cancelled"
        assert events[-1].payload["steps"] == 1
        assert events[-1].payload["output"] == ""
        assert events[-1].payload["usage"]["total_tokens"] == 0
        assert events[-1].payload["duration_ms"] > 0

        # The answer that started is closed and stored, empty, so the session
        # does not end on a question nobody answered.
        assert events[-2].type == "message_end"
        assert events[-2].payload["message"]["stop_reason"] == "aborted"

        stored = await store.messages("s1")
        assert [message.role for message in stored] == ["user", "assistant"]
        assert is_aborted(stored[-1])
        assert stored[-1].content == []

    asyncio.run(scenario())


def test_cancellation_keeps_the_part_of_the_answer_that_arrived() -> None:
    async def scenario() -> None:
        events: list[RunEvent] = []
        started = asyncio.Event()

        class HalfThenStuck:
            model = "test-model"

            async def complete(
                self,
                messages: list[Any],
                tools: list[Any] | None = None,
                **kwargs: Any,
            ) -> AssistantMessage:
                on_delta = kwargs["on_delta"]
                await on_delta(Delta(kind="thinking", text="I have a tool"))
                await on_delta(Delta(kind="text", text="Let me check"))
                await on_delta(Delta(kind="text", text=" the clock."))
                started.set()
                await asyncio.sleep(10)
                raise AssertionError("unreachable")

        store = InMemorySessionStore()
        loop = AgentLoop(
            llm=HalfThenStuck(),
            tools=ToolRegistry(),
            events=make_bus(events),
            store=store,
        )
        task = asyncio.create_task(
            loop.run(
                session_id="s1",
                user_input="what time is it",
                profile=make_profile(tools=()),
            )
        )

        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        # What the user saw on screen is still there, and the run says so.
        stored = await store.messages("s1")
        assert stored[-1].text == "Let me check the clock."
        assert stored[-1].thinking == "I have a tool"
        assert is_aborted(stored[-1])
        assert events[-1].payload["output"] == "Let me check the clock."

    asyncio.run(scenario())


def test_the_turn_after_a_cancellation_hangs_off_the_partial_answer() -> None:
    async def scenario() -> None:
        started = asyncio.Event()

        class HalfThenStuck:
            model = "test-model"

            async def complete(
                self,
                messages: list[Any],
                tools: list[Any] | None = None,
                **kwargs: Any,
            ) -> AssistantMessage:
                on_delta = kwargs["on_delta"]
                await on_delta(Delta(kind="text", text="half an ans"))
                started.set()
                await asyncio.sleep(10)
                raise AssertionError("unreachable")

        store = InMemorySessionStore()
        interrupted = AgentLoop(
            llm=HalfThenStuck(),
            tools=ToolRegistry(),
            events=make_bus([]),
            store=store,
        )
        task = asyncio.create_task(
            interrupted.run(
                session_id="s1",
                user_input="first",
                profile=make_profile(tools=()),
            )
        )
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        llm = FakeLLM([assistant(TextContent(text="second answer"))])
        await AgentLoop(
            llm=llm,
            tools=ToolRegistry(),
            events=make_bus([]),
            store=store,
        ).run(
            session_id="s1",
            user_input="second",
            profile=make_profile(tools=()),
        )

        # The second question follows the aborted answer, not the first
        # question. Half an answer is not sent back, so the model reads the two
        # questions in a row -- which is what happened.
        stored = await store.messages("s1")
        assert [message.role for message in stored] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert is_aborted(stored[1])
        assert stored[3].text == "second answer"
        sent = llm.requests[0]["messages"]
        assert [message.role for message in sent] == ["system", "user", "user"]

        await assert_no_question_below_a_question(store, "s1")

    asyncio.run(scenario())


def test_failed_run_keeps_the_provider_detail() -> None:
    async def scenario() -> None:
        events: list[RunEvent] = []
        store = InMemorySessionStore()
        detail = ModelError(
            type="RateLimitError",
            message="slow down",
            provider="deepseek",
            status_code=429,
            body='{"error": "rate"}',
        )
        llm = FakeLLM(
            [
                assistant(
                    stop_reason="error",
                    error_message="RateLimitError: slow down",
                    error=detail,
                )
            ]
        )
        loop = AgentLoop(
            llm=llm,
            tools=make_registry([]),
            events=make_bus(events),
            store=store,
        )

        result = await loop.run(
            session_id="s1",
            user_input="hi",
            profile=make_profile(),
        )

        assert result.error_message == "RateLimitError: slow down"
        failed = events[-1]
        assert failed.type == "run_failed"
        assert failed.payload["error"]["status_code"] == 429
        assert failed.payload["error"]["body"] == '{"error": "rate"}'

        # The transcript explains the gap too, without the trace.
        stored = await store.messages("s1")
        assert stored[-1].error is not None
        assert stored[-1].error.status_code == 429

    asyncio.run(scenario())


def test_a_round_cut_off_during_a_tool_is_skipped_but_the_rest_is_kept() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await store.ensure("s1", agent="test")
        await store.append("s1", [UserMessage(content="do it")], ids=["u1"])
        # What a run cancelled mid-tool leaves behind: a call with no result.
        await store.append(
            "s1",
            [
                assistant(
                    ToolCallContent(id="c1", name="echo", arguments={"text": "hi"}),
                    stop_reason="tool_use",
                )
            ],
            ids=["a1"],
        )

        llm = FakeLLM([assistant(TextContent(text="ok"))])
        await AgentLoop(
            llm=llm,
            tools=make_registry([]),
            events=make_bus([]),
            store=store,
        ).run(session_id="s1", user_input="again", profile=make_profile())

        # The unanswered call is not replayed, so the two questions are read in
        # a row. Nothing was removed from the session.
        sent = llm.requests[0]["messages"]
        assert [message.role for message in sent] == ["system", "user", "user"]
        assert len(await store.all_entries("s1")) == 4

        # The dangling round is in the middle of the path now. The turn after
        # next must still see the exchange that followed it.
        later = FakeLLM([assistant(TextContent(text="third answer"))])
        await AgentLoop(
            llm=later,
            tools=make_registry([]),
            events=make_bus([]),
            store=store,
        ).run(session_id="s1", user_input="third", profile=make_profile())

        sent = later.requests[0]["messages"]
        assert [message.role for message in sent] == [
            "system",
            "user",
            "user",
            "assistant",
            "user",
        ]
        assert sent[2].content == "again"
        assert sent[3].text == "ok"
        assert len(await store.all_entries("s1")) == 6

    asyncio.run(scenario())


def test_a_partly_answered_tool_round_is_dropped_whole() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await store.ensure("s1", agent="test")
        await store.append("s1", [UserMessage(content="do both")], ids=["u1"])
        await store.append(
            "s1",
            [
                assistant(
                    ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
                    ToolCallContent(id="c2", name="echo", arguments={"text": "b"}),
                    stop_reason="tool_use",
                )
            ],
            ids=["a1"],
        )
        # Cancelled after the first result landed: c2 will never have one.
        await store.append(
            "s1",
            [ToolResultMessage(tool_call_id="c1", tool_name="echo", content="a")],
            ids=["r1"],
        )
        await store.append("s1", [UserMessage(content="next")], ids=["u2"])
        await store.append("s1", [assistant(TextContent(text="after"))], ids=["a2"])

        llm = FakeLLM([assistant(TextContent(text="third"))])
        await AgentLoop(
            llm=llm,
            tools=make_registry([]),
            events=make_bus([]),
            store=store,
        ).run(session_id="s1", user_input="third", profile=make_profile())

        # The whole round goes -- including the result that landed -- so the
        # model never sees half a tool call.
        sent = llm.requests[0]["messages"]
        assert [message.role for message in sent] == [
            "system",
            "user",
            "user",
            "assistant",
            "user",
        ]
        assert sent[1].content == "do both"
        assert sent[2].content == "next"
        assert sent[3].text == "after"

    asyncio.run(scenario())


def test_a_store_failure_ends_the_trace_and_still_raises() -> None:
    class BrokenStore(InMemorySessionStore):
        def __init__(self) -> None:
            super().__init__()
            self.appends = 0

        async def append(self, session_id, messages, *, ids=None, parent_id=None):
            self.appends += 1
            if self.appends == 2:
                raise RuntimeError("disk on fire")
            return await super().append(
                session_id, messages, ids=ids, parent_id=parent_id
            )

    async def scenario() -> None:
        events: list[RunEvent] = []
        loop = AgentLoop(
            llm=FakeLLM([assistant(TextContent(text="hello"))]),
            tools=make_registry([]),
            events=make_bus(events),
            store=BrokenStore(),
        )

        with pytest.raises(RuntimeError, match="disk on fire"):
            await loop.run(
                session_id="s1",
                user_input="hi",
                profile=make_profile(tools=()),
            )

        # The run still raises, but the trace has a reason for ending.
        assert events[-1].type == "run_failed"
        assert events[-1].payload["error_message"] == "RuntimeError: disk on fire"
        assert events[-1].payload["steps"] == 1
        assert events[-1].payload["duration_ms"] >= 0

    asyncio.run(scenario())


def test_a_later_run_updates_the_session_model() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        loop = AgentLoop(
            llm=FakeLLM(
                [
                    assistant(TextContent(text="one")),
                    assistant(TextContent(text="two")),
                ]
            ),
            tools=make_registry([]),
            events=make_bus([]),
            store=store,
        )
        profile = make_profile(tools=())

        first = profile.model_copy(update={"model": "first-model"})
        second = profile.model_copy(update={"model": "second-model"})
        await loop.run(session_id="s1", user_input="hi", profile=first)
        await loop.run(session_id="s1", user_input="again", profile=second)

        record = await store.get("s1")
        assert record.model == "second-model"

    asyncio.run(scenario())
