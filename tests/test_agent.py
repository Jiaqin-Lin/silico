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
from app.core.events import AgentEvent
from app.core.messages import (
    Delta,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
    is_aborted,
)
from app.core.tool_execution import complete_tool_rounds
from tests.fakes import (
    FakeLLM,
    FixedClock,
    GatedLLM,
    assistant,
    make_tools,
)


def build(llm, **options: object) -> tuple[Agent, list[AgentEvent]]:  # type: ignore[no-untyped-def]
    agent = Agent(AgentOptions(stream_fn=llm, tools=make_tools([]), **options))  # type: ignore[arg-type]
    events: list[AgentEvent] = []
    agent.subscribe(events.append)
    return agent, events


def test_an_agent_runs_a_whole_turn_without_any_storage() -> None:
    async def scenario() -> None:
        llm = FakeLLM([assistant(TextContent(text="hello"))])
        agent, events = build(llm)

        await agent.prompt("hi")

        assert [message.role for message in agent.state.messages] == [
            "user",
            "assistant",
        ]
        assert agent.state.messages[-1].text == "hello"
        assert agent.state.is_streaming is False
        assert agent.state.error_message is None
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
        assert events[-1].messages == agent.state.messages

    asyncio.run(scenario())


def test_the_prompt_timestamp_comes_from_the_injected_clock() -> None:
    async def scenario() -> None:
        moment = datetime(2020, 5, 4, 3, 2, 1, tzinfo=UTC)
        agent, _ = build(
            FakeLLM([assistant(TextContent(text="ok"))]), clock=FixedClock(moment)
        )

        await agent.prompt("hi")

        assert agent.state.messages[0].timestamp == moment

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
        agent = Agent(AgentOptions(stream_fn=llm, tools=make_tools(recorder)))

        await agent.prompt("both")

        results = [
            message
            for message in agent.state.messages
            if isinstance(message, ToolResultMessage)
        ]
        assert [result.tool_call_id for result in results] == ["c1", "c2"]
        assert [result.content for result in results] == ["echo: a", "echo: b"]
        assert recorder == [
            {"tool": "echo", "text": "a"},
            {"tool": "echo", "text": "b"},
        ]

    asyncio.run(scenario())


def test_a_half_written_tool_round_is_dropped_before_the_request() -> None:
    async def scenario() -> None:
        llm = FakeLLM([assistant(TextContent(text="ok"))])
        agent = Agent(
            AgentOptions(
                stream_fn=llm,
                messages=[
                    UserMessage(content="go"),
                    assistant(
                        ToolCallContent(id="c9", name="echo", arguments={"text": "x"}),
                        stop_reason="tool_use",
                    ),
                ],
                convert_to_llm=_whole_rounds,
            )
        )

        await agent.prompt("again")

        sent = llm.requests[0]["messages"]
        assert [message.role for message in sent] == ["user", "user"]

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
        task = asyncio.create_task(agent.prompt("go"))
        await asyncio.wait_for(started.wait(), timeout=1)

        agent.abort()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert agent.state.is_streaming is False
        last = agent.state.messages[-1]
        assert is_aborted(last)
        assert last.text == "half"
        assert any(event.type == "message_end" for event in events)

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
        agent, _ = build(llm, get_follow_up_messages=lambda: _drain(queue))

        await agent.prompt("go")

        assert llm.requests[1]["messages"][-1].content == "say one more thing"
        assert [message.role for message in agent.state.messages] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert agent.state.messages[-1].text == "second"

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
        agent, _ = build(llm, finish_turn=finish_turn)

        await agent.prompt("go")

        assert calls == 1
        assert len(llm.requests) == 1
        assert agent.state.messages[-1].role == "toolResult"

    asyncio.run(scenario())


def test_a_second_prompt_while_streaming_is_refused() -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        llm = GatedLLM([assistant(TextContent(text="one"))], started, release)
        agent, _ = build(llm)

        task = asyncio.create_task(agent.prompt("first"))
        await started.wait()

        with pytest.raises(RuntimeError, match="already running"):
            await agent.prompt("second")

        release.set()
        await task
        assert agent.state.messages[0].content == "first"

    asyncio.run(scenario())


def test_wait_for_idle_returns_only_after_the_run_finished() -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        llm = GatedLLM([assistant(TextContent(text="done"))], started, release)
        agent, _ = build(llm)

        task = asyncio.create_task(agent.prompt("go"))
        await started.wait()
        release.set()
        await agent.wait_for_idle()

        assert task.done()
        assert agent.state.is_streaming is False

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
                tools=make_tools([]),
            )
        )
        agent.subscribe(first)
        agent.subscribe(second)

        await agent.prompt("go")

        assert seen[:4] == [
            "sync:agent_start",
            "async:agent_start",
            "sync:message_start",
            "async:message_start",
        ]
        assert len(seen) == 16

    asyncio.run(scenario())


async def _drain(queue: list[str]) -> list[UserMessage]:
    return [UserMessage(content=queue.pop(0))] if queue else []


async def _whole_rounds(messages: list) -> list:  # type: ignore[type-arg]
    return complete_tool_rounds(messages)
