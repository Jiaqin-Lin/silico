import asyncio
from typing import Any

import pytest
from pydantic import BaseModel

from app.agent.loop import AgentLoop
from app.agent.profile import AgentProfile
from app.infra.events import Event, EventBus
from app.infra.llm import (
    AssistantMessage,
    Delta,
    TextContent,
    ThinkingContent,
    ToolCallContent,
    Usage,
)
from app.infra.store import InMemoryMessageStore
from app.infra.tools import ToolContext, ToolRegistry, tool


def make_registry(recorder: list[dict[str, Any]]) -> ToolRegistry:
    class EchoArgs(BaseModel):
        text: str

    @tool(EchoArgs, name="echo", description="Echo text", timeout_s=5.0)
    def echo(args: EchoArgs, ctx: ToolContext) -> str:
        recorder.append({"tool": "echo", "text": args.text})
        return f"echo: {args.text}"

    class OtherArgs(BaseModel):
        text: str = ""

    @tool(OtherArgs, name="other", description="Another tool", timeout_s=5.0)
    def other(args: OtherArgs, ctx: ToolContext) -> str:
        recorder.append({"tool": "other", "text": args.text})
        return "other"

    return ToolRegistry([echo, other])


def make_profile(
    *, tools: tuple[str, ...] = ("echo",), max_steps: int = 4
) -> AgentProfile:
    return AgentProfile(
        name="test",
        system_prompt="You are a test agent.",
        tools=list(tools),
        max_steps=max_steps,
    )


def make_bus(events: list[Event]) -> EventBus:
    bus = EventBus()

    async def record(event: Event) -> None:
        events.append(event)

    bus.subscribe("*", record)
    return bus


class FakeLLM:
    def __init__(self, replies: list[AssistantMessage]) -> None:
        self._replies = list(replies)
        self.requests: list[dict[str, Any]] = []

    async def complete(
        self,
        messages: list[Any],
        tools: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> AssistantMessage:
        self.requests.append({"messages": list(messages), "tools": tools, **kwargs})
        if not self._replies:
            raise AssertionError("FakeLLM ran out of replies")
        return self._replies.pop(0)


class StreamingFakeLLM(FakeLLM):
    """Reports deltas the way the real client does, before returning."""

    def __init__(self, replies: list[AssistantMessage], deltas: list[Delta]) -> None:
        super().__init__(replies)
        self._deltas = deltas

    async def complete(self, messages, tools=None, **kwargs):  # type: ignore[no-untyped-def]
        on_delta = kwargs.get("on_delta")
        for delta in self._deltas:
            result = on_delta(delta)
            if asyncio.iscoroutine(result):
                await result
        return await super().complete(messages, tools, **kwargs)


def assistant(
    *content: TextContent | ThinkingContent | ToolCallContent,
    stop_reason: str = "stop",
    usage: Usage | None = None,
    error_message: str | None = None,
) -> AssistantMessage:
    return AssistantMessage(
        content=list(content),
        model="fake",
        stop_reason=stop_reason,
        usage=usage or Usage(),
        error_message=error_message,
    )


def test_plain_answer_completes() -> None:
    async def scenario() -> None:
        events: list[Event] = []
        store = InMemoryMessageStore()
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

        stored = await store.load("s1")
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
        # Every event belongs to the session and is numbered in order.
        assert {event.session_id for event in events} == {"s1"}
        assert [event.seq for event in events] == list(range(1, len(events) + 1))

    asyncio.run(scenario())


def test_streaming_answer_emits_deltas_between_start_and_end() -> None:
    async def scenario() -> None:
        events: list[Event] = []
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
            store=InMemoryMessageStore(),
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

        deltas = [event.data for event in events if event.type == "message_delta"]
        assert [delta["kind"] for delta in deltas] == [
            "thinking",
            "thinking",
            "text",
            "text",
        ]
        assert "".join(delta["delta"] for delta in deltas) == "let me thinkhi"

        # The started message is empty; the ended one is complete.
        started = events[types.index("message_start", 3)].data["message"]
        ended = events[types.index("message_end", 3)].data["message"]
        assert started["content"] == []
        assert [block["type"] for block in ended["content"]] == ["thinking", "text"]
        assert ended["content"][0]["thinking"] == "let me think"

    asyncio.run(scenario())


def test_tool_call_runs_and_feeds_result_back() -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        events: list[Event] = []
        store = InMemoryMessageStore()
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

        stored = await store.load("s1")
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
        assert tool_finished.data["is_error"] is False
        assert tool_finished.data["content"] == "echo: hi"

    asyncio.run(scenario())


def test_registered_but_unselected_tool_is_rejected() -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        store = InMemoryMessageStore()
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
        stored = await store.load("s1")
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
            store=InMemoryMessageStore(),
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
        events: list[Event] = []
        store = InMemoryMessageStore()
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
        assert events[-1].data["error_message"] == "provider exploded"

        # The failed assistant message is still stored for inspection.
        stored = await store.load("s1")
        assert [message.role for message in stored] == ["user", "assistant"]

    asyncio.run(scenario())


def test_truncated_reply_does_not_execute_tool_calls() -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        events: list[Event] = []
        store = InMemoryMessageStore()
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
        stored = await store.load("s1")
        tool_message = stored[2]
        assert tool_message.is_error is True
        assert "output token limit" in tool_message.content

        tool_finished = next(event for event in events if event.type == "tool_finished")

    asyncio.run(scenario())


def test_bad_tool_arguments_are_reported_without_running() -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        store = InMemoryMessageStore()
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
        stored = await store.load("s1")
        assert stored[2].is_error is True
        assert "bad json" in stored[2].content

    asyncio.run(scenario())


def test_cancellation_emits_terminal_event_and_propagates() -> None:
    async def scenario() -> None:
        events: list[Event] = []
        started = asyncio.Event()

        class SlowLLM:
            async def complete(
                self,
                messages: list[Any],
                tools: list[Any] | None = None,
                **kwargs: Any,
            ) -> AssistantMessage:
                started.set()
                await asyncio.sleep(10)
                raise AssertionError("unreachable")

        store = InMemoryMessageStore()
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
        assert events[-1].data["steps"] == 1
        assert events[-1].data["output"] == ""
        assert events[-1].data["usage"]["total_tokens"] == 0
        assert events[-1].data["duration_ms"] > 0

        # The started assistant message is intentionally left unterminated.
        assert events[-2].type == "message_start"

        stored = await store.load("s1")
        assert [message.role for message in stored] == ["user"]

    asyncio.run(scenario())
