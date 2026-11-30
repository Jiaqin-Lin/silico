"""`Agent` without a session, a store, or a database.

A scripted stream function and a list as the subscriber are enough to drive a
whole run, which is the point of keeping the kernel free of storage.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from app.core.agent import Agent, AgentOptions
from app.core.agent_loop import TurnDecision
from app.core.events import AgentEvent, MessageEnd, MessageUpdate
from app.core.messages import (
    Delta,
    Message,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
    content_text,
    is_aborted,
)
from tests.fakes import (
    FakeLLM,
    StreamingFakeLLM,
    assistant,
    make_tools,
    request_options,
)


def user_message(text: str) -> UserMessage:
    """The message a test hands to `Agent.prompt`."""
    return UserMessage(content=[TextContent(text=text)])


def build(llm, **options: object) -> tuple[Agent, list[AgentEvent]]:  # type: ignore[no-untyped-def]
    defaults = {
        "tools": make_tools([]),
        "get_request_options": request_options(llm.model),
    }
    agent = Agent(AgentOptions(stream_fn=llm, **{**defaults, **options}))  # type: ignore[arg-type]
    events: list[AgentEvent] = []
    agent.subscribe(events.append)
    return agent, events


def run_messages(events: list[AgentEvent]) -> list[Message]:
    """Every message the run emitted, in the order it appeared."""
    return [event.message for event in events if isinstance(event, MessageEnd)]


def test_an_agent_runs_a_whole_turn_without_any_storage() -> None:
    async def scenario() -> None:
        llm = FakeLLM([assistant(TextContent(text="hello"))])
        agent, events = build(llm)

        await agent.prompt(user_message("hi"))

        assert [message.role for message in run_messages(events)] == [
            "user",
            "assistant",
        ]
        assert run_messages(events)[-1].text == "hello"
        assert [event.type for event in events] == [
            "agent_start",
            "message_start",
            "message_end",
            "turn_start",
            "message_start",
            "message_end",
            "turn_end",
            "agent_end",
        ]
        assert events[-1].messages == run_messages(events)

    asyncio.run(scenario())


def test_the_prompt_message_reaches_the_run_unchanged() -> None:
    async def scenario() -> None:
        moment = datetime(2020, 5, 4, 3, 2, 1, tzinfo=UTC)
        prompt = UserMessage(content=[TextContent(text="hi")], timestamp=moment)
        llm = FakeLLM([assistant(TextContent(text="ok"))])
        agent, events = build(llm)

        await agent.prompt(prompt)

        assert run_messages(events)[0] == prompt
        assert llm.requests[0]["messages"][0] == prompt

    asyncio.run(scenario())


def test_the_request_and_its_streamed_messages_share_the_named_model() -> None:
    async def scenario() -> None:
        llm = StreamingFakeLLM(
            [assistant(TextContent(text="ok"))],
            [Delta(kind="text", text="o")],
        )
        agent, events = build(llm, get_request_options=request_options("named-model"))

        await agent.prompt(user_message("hi"))

        assert llm.requests[0]["model"] == "named-model"
        partials = [
            event.message.model for event in events if isinstance(event, MessageUpdate)
        ]
        assert partials == ["named-model"]

    asyncio.run(scenario())


def test_tool_results_keep_the_order_of_the_calls() -> None:
    async def scenario() -> None:
        recorder: list[dict[str, object]] = []
        llm = FakeLLM(
            [
                assistant(
                    ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
                    ToolCallContent(id="c2", name="echo", arguments={"text": "b"}),
                    stop_reason="tool_use",
                ),
                assistant(TextContent(text="done")),
            ]
        )
        agent = Agent(
            AgentOptions(
                stream_fn=llm,
                get_request_options=request_options(llm.model),
                tools=make_tools(recorder),
            )
        )
        events: list[AgentEvent] = []
        agent.subscribe(events.append)

        await agent.prompt(user_message("both"))

        results = [
            message
            for message in run_messages(events)
            if isinstance(message, ToolResultMessage)
        ]
        assert [result.tool_call_id for result in results] == ["c1", "c2"]
        assert [content_text(result.content) for result in results] == [
            "echo: a",
            "echo: b",
        ]
        assert recorder == [
            {"tool": "echo", "text": "a"},
            {"tool": "echo", "text": "b"},
        ]

    asyncio.run(scenario())


def test_abort_keeps_the_partial_answer_and_marks_it_aborted() -> None:
    async def scenario() -> None:
        started = asyncio.Event()

        class HalfThenStuck:
            model = "test-model"

            async def __call__(self, request: object, *, on_delta=None) -> None:
                await on_delta(Delta(kind="text", text="half"))
                started.set()
                await asyncio.sleep(10)

        agent, events = build(HalfThenStuck())
        task = asyncio.create_task(agent.prompt(user_message("go")))
        await asyncio.wait_for(started.wait(), timeout=1)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        last = run_messages(events)[-1]
        assert is_aborted(last)
        assert last.text == "half"

    asyncio.run(scenario())


def test_a_follow_up_keeps_the_run_alive_after_a_plain_answer() -> None:
    async def scenario() -> None:
        queue = ["say one more thing"]
        llm = FakeLLM(
            [
                assistant(TextContent(text="first")),
                assistant(TextContent(text="second")),
            ]
        )
        agent, events = build(llm, get_follow_up_messages=lambda: _drain(queue))

        await agent.prompt(user_message("go"))

        assert (
            content_text(llm.requests[1]["messages"][-1].content)
            == "say one more thing"
        )
        assert [message.role for message in run_messages(events)] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert run_messages(events)[-1].text == "second"

    asyncio.run(scenario())


def test_finish_turn_can_end_the_run_before_another_request() -> None:
    async def scenario() -> None:
        calls = 0

        async def finish_turn(turn):  # type: ignore[no-untyped-def]
            nonlocal calls
            calls += 1
            return TurnDecision("end")

        llm = FakeLLM(
            [
                assistant(
                    ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
                    stop_reason="tool_use",
                )
            ]
        )
        agent, events = build(llm, finish_turn=finish_turn)

        await agent.prompt(user_message("go"))

        assert calls == 1
        assert len(llm.requests) == 1
        assert run_messages(events)[-1].role == "toolResult"

    asyncio.run(scenario())


def test_every_subscriber_sees_every_event() -> None:
    async def scenario() -> None:
        seen: list[str] = []

        def first(event: AgentEvent) -> None:
            seen.append(f"sync:{event.type}")

        async def second(event: AgentEvent) -> None:
            seen.append(f"async:{event.type}")

        agent = Agent(
            AgentOptions(
                stream_fn=FakeLLM([assistant(TextContent(text="ok"))]),
                get_request_options=request_options("fake-model"),
                tools=make_tools([]),
            )
        )
        agent.subscribe(first)
        agent.subscribe(second)

        await agent.prompt(user_message("go"))

        assert seen[:4] == [
            "sync:agent_start",
            "async:agent_start",
            "sync:message_start",
            "async:message_start",
        ]
        assert len(seen) == 16

    asyncio.run(scenario())


async def _drain(queue: list[str]) -> list[UserMessage]:
    return [UserMessage(content=[TextContent(text=queue.pop(0))])] if queue else []
