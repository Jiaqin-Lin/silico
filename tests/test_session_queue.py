"""What a session does when a second message arrives while it is thinking."""

from __future__ import annotations

import asyncio

import pytest

from app.agent import NotRunning, UnknownInput
from app.agent.session import AgentSession
from app.core.messages import TextContent, ToolCallContent
from app.store import EventBus, RunEvent
from tests.fakes import (
    FakeLLM,
    FixedClock,
    GatedLLM,
    InMemorySessionStore,
    assistant,
    make_bus,
    make_config,
    make_registry,
    session_over,
)


def build(
    store: InMemorySessionStore,
    llm: FakeLLM,
    events: list[RunEvent] | None = None,
) -> AgentSession:
    return session_over(
        store,
        stream_fn=llm,
        tools=make_registry([]),
        events=make_bus(events) if events is not None else EventBus(),
    )


def test_a_steer_message_is_delivered_after_the_current_turn() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        started = asyncio.Event()
        release = asyncio.Event()
        llm = GatedLLM(
            [
                assistant(TextContent(text="first")),
                assistant(TextContent(text="second")),
            ],
            started,
            release,
        )
        events: list[RunEvent] = []
        conversation = build(store, llm, events)
        config = make_config(tools=())

        run = asyncio.create_task(
            conversation.say(session_id="s1", text="go", config=config)
        )
        await started.wait()
        release.set()
        await conversation.steer("s1", "change of plan")

        result = await run

        assert result.output == "second"
        assert result.steps == 2
        assert [message.role for message in result.messages] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert [message.role for message in await store.messages("s1")] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert (await store.messages("s1"))[2].content == "change of plan"

        # The first request could not contain the message: it arrived while the
        # request was still open. The second one has it as the newest message.
        assert [
            message.content
            for message in llm.requests[0]["messages"]
            if message.role == "user"
        ] == ["go"]
        assert llm.requests[1]["messages"][-1].content == "change of plan"

        assert [event.type for event in events if event.type != "queue_update"] == [
            "run_started",
            "message_start",
            "message_end",
            "turn_start",
            "message_start",
            "message_end",
            "turn_end",
            "turn_start",
            "message_start",
            "message_end",
            "message_start",
            "message_end",
            "turn_end",
            "run_finished",
        ]
        updates = [event.payload for event in events if event.type == "queue_update"]
        assert {
            (update["kind"], update["step"], update["taken"]) for update in updates
        } == {("steering", 1, 1)}
        assert all(update["pending"] == 0 for update in updates)
        steered = [
            event
            for event in events
            if event.type == "message_end"
            and event.payload["message"]["role"] == "user"
            and event.payload["message"]["content"] == "change of plan"
        ]
        assert [event.payload["step"] for event in steered] == [2]

    asyncio.run(scenario())


def test_only_one_queued_steer_message_enters_per_turn() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        started = asyncio.Event()
        release = asyncio.Event()
        llm = GatedLLM(
            [assistant(TextContent(text=text)) for text in ("one", "two", "three")],
            started,
            release,
        )
        events: list[RunEvent] = []
        conversation = build(store, llm, events)
        config = make_config(tools=())

        run = asyncio.create_task(
            conversation.say(session_id="s1", text="go", config=config)
        )
        await started.wait()
        release.set()
        await conversation.steer("s1", "first hint")
        await conversation.steer("s1", "second hint")

        await run

        updates = [
            (event.payload["taken"], event.payload["pending"])
            for event in events
            if event.type == "queue_update"
        ]
        # The first poll leaves the second hint waiting; the second poll takes it.
        assert updates == [(1, 1), (1, 0)]

        assert llm.requests[1]["messages"][-1].content == "first hint"
        assert llm.requests[2]["messages"][-1].content == "second hint"
        assert [
            message.content
            for message in llm.requests[2]["messages"]
            if message.role == "user"
        ] == ["go", "first hint", "second hint"]

    asyncio.run(scenario())


def test_a_follow_up_waits_until_the_agent_would_stop() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        started = asyncio.Event()
        release = asyncio.Event()
        llm = GatedLLM(
            [
                assistant(
                    ToolCallContent(id="c1", name="echo", arguments={"text": "hi"}),
                    stop_reason="tool_use",
                ),
                assistant(TextContent(text="after the tool")),
                assistant(TextContent(text="after the queue")),
            ],
            started,
            release,
        )
        conversation = build(store, llm)
        config = make_config(tools=("echo",))

        run = asyncio.create_task(
            conversation.say(session_id="s1", text="go", config=config)
        )
        await started.wait()
        await conversation.follow_up("s1", "and then say goodbye")
        release.set()

        result = await run

        assert result.output == "after the queue"
        assert result.steps == 3
        assert [
            message.content
            for message in llm.requests[1]["messages"]
            if message.role == "user"
        ] == ["go"]
        assert [
            message.content
            for message in llm.requests[2]["messages"]
            if message.role == "user"
        ] == ["go", "and then say goodbye"]
        assert [entry.kind for entry in await store.path("s1")] == [
            "user",
            "assistant",
            "toolResult",
            "assistant",
            "user",
            "assistant",
        ]

    asyncio.run(scenario())


def test_steering_a_session_that_is_not_running_is_refused() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        conversation = build(store, GatedLLM([], asyncio.Event(), asyncio.Event()))

        with pytest.raises(NotRunning, match="not running"):
            await conversation.steer("s1", "hello")
        with pytest.raises(NotRunning, match="not running"):
            await conversation.follow_up("s1", "hello")

    asyncio.run(scenario())


def test_a_cancelled_run_gives_its_queue_back() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        started = asyncio.Event()
        release = asyncio.Event()
        llm = GatedLLM([assistant(TextContent(text="next time"))], started, release)
        conversation = build(store, llm)
        config = make_config(tools=())

        run = asyncio.create_task(
            conversation.say(session_id="s1", text="go", config=config)
        )
        await started.wait()
        cancelled_input = await conversation.steer("s1", "queued but never delivered")
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run

        # The queue is given back, and the message says what happened to it.
        given_back = await conversation.input_state("s1", cancelled_input)
        assert (given_back.status, given_back.reason) == ("unanswered", "aborted")

        with pytest.raises(NotRunning):
            await conversation.steer("s1", "too late")

        result = await conversation.say(session_id="s1", text="again", config=config)

        assert result.output == "next time"
        assert [
            message.content
            for message in llm.requests[-1]["messages"]
            if message.role == "user"
        ] == ["go", "again"]

    asyncio.run(scenario())


def test_a_follow_up_that_was_answered_reports_done() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        started = asyncio.Event()
        release = asyncio.Event()
        llm = GatedLLM(
            [
                assistant(TextContent(text="first")),
                assistant(TextContent(text="second")),
            ],
            started,
            release,
        )
        conversation = build(store, llm)

        run = asyncio.create_task(
            conversation.say(session_id="s1", text="go", config=make_config(tools=()))
        )
        await started.wait()
        input_id = await conversation.follow_up("s1", "and then?")
        release.set()
        result = await run

        assert result.output == "second"
        state = await conversation.input_state("s1", input_id)
        assert (state.status, state.reason) == ("done", None)
        assert state.taken_at is not None and state.settled_at is not None

    asyncio.run(scenario())


def test_a_follow_up_the_step_limit_cut_off_says_so() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        started = asyncio.Event()
        release = asyncio.Event()
        llm = GatedLLM(
            [
                assistant(
                    ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
                    stop_reason="tool_use",
                ),
                assistant(
                    ToolCallContent(id="c2", name="echo", arguments={"text": "b"}),
                    stop_reason="tool_use",
                ),
            ],
            started,
            release,
        )
        conversation = session_over(
            store,
            stream_fn=llm,
            tools=make_registry([]),
            events=EventBus(),
        )
        config = make_config(max_steps=2)

        run = asyncio.create_task(
            conversation.say(session_id="s1", text="go", config=config)
        )
        await started.wait()
        input_id = await conversation.follow_up("s1", "one more thing")
        release.set()
        result = await run

        # The run stopped on its step limit without ever polling the queue.
        assert result.stop_reason == "max_steps"
        state = await conversation.input_state("s1", input_id)
        assert (state.status, state.reason) == ("unanswered", "max_steps")
        assert state.content == "one more thing"

    asyncio.run(scenario())


def test_an_input_is_readable_by_the_id_it_was_queued_with() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        started = asyncio.Event()
        release = asyncio.Event()
        llm = GatedLLM(
            [
                assistant(TextContent(text="first")),
                assistant(TextContent(text="second")),
            ],
            started,
            release,
        )
        conversation = build(store, llm)

        run = asyncio.create_task(
            conversation.say(session_id="s1", text="go", config=make_config(tools=()))
        )
        await started.wait()
        steer_id = await conversation.steer("s1", "this way")
        waiting = await conversation.input_state("s1", steer_id)
        assert (waiting.status, waiting.kind) == ("queued", "steering")
        release.set()
        await run

        delivered = await conversation.input_state("s1", steer_id)
        assert (delivered.status, delivered.content) == ("done", "this way")
        with pytest.raises(UnknownInput, match="no input"):
            await conversation.input_state("s1", "no-such-input")

    asyncio.run(scenario())


def test_the_next_run_closes_what_a_dead_run_left_queued() -> None:
    async def scenario() -> None:
        clock = FixedClock()
        store = InMemorySessionStore(clock=clock)
        await store.ensure("s1", agent="test")
        await store.leases.acquire("s1", holder="died", ttl_s=1)
        lost = await store.inputs.push("s1", "steering", "the process died")

        clock.advance(3600)
        conversation = build(store, FakeLLM([assistant(TextContent(text="hello"))]))
        await conversation.say(
            session_id="s1", text="again", config=make_config(tools=())
        )

        state = await conversation.input_state("s1", lost.id)
        assert (state.status, state.reason) == ("unanswered", "aborted")

    asyncio.run(scenario())
