"""What a session does when a second message arrives while it is thinking."""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from app.agent import NotRunning, UnknownInput
from app.core.messages import (
    ImageContent,
    TextContent,
    ToolCallContent,
    content_text,
)
from app.store.session import MessageEntry
from tests.fakes import (
    FakeLLM,
    GatedLLM,
    assistant,
    file_store,
    make_config,
    make_registry,
    session_for,
)


async def build(tmp_path: Path, llm: FakeLLM, *, config=None):  # type: ignore[no-untyped-def]
    store = file_store(tmp_path / "sessions")
    record = await store.create(agent="test", cwd=str(tmp_path))
    return (
        session_for(
            store,
            record,
            llm,
            tools=make_registry([]),
            config=config,
        ),
        store,
        record,
    )


def test_a_steer_message_is_delivered_after_the_current_turn(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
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
        conversation, store, record = await build(
            tmp_path, llm, config=make_config(tools=())
        )

        run = asyncio.create_task(conversation.say("go"))
        await started.wait()
        await conversation.steer("change of plan")
        release.set()

        result = await run

        assert result.output == "second"
        assert result.steps == 2
        assert [message.role for message in result.messages] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert [entry.message.role for entry in await store.path(record.id)] == [
            "system",
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        stored = (await store.path(record.id))[3]
        assert isinstance(stored, MessageEntry)
        assert content_text(stored.message.content) == "change of plan"

        assert [
            content_text(message.content)
            for message in llm.requests[0]["messages"]
            if message.role == "user"
        ] == ["go"]
        assert content_text(llm.requests[1]["messages"][-1].content) == "change of plan"

    asyncio.run(scenario())


def test_only_one_queued_steer_message_enters_per_turn(tmp_path: Path) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        llm = GatedLLM(
            [assistant(TextContent(text=text)) for text in ("one", "two", "three")],
            started,
            release,
        )
        conversation, _, _ = await build(tmp_path, llm, config=make_config(tools=()))

        run = asyncio.create_task(conversation.say("go"))
        await started.wait()
        first = await conversation.steer("first hint")
        second = await conversation.steer("second hint")
        release.set()

        result = await run

        assert result.steps == 3
        assert content_text(llm.requests[1]["messages"][-1].content) == "first hint"
        assert content_text(llm.requests[2]["messages"][-1].content) == "second hint"
        assert (await conversation.input_state(first)).status == "done"
        assert (await conversation.input_state(second)).status == "done"

    asyncio.run(scenario())


def test_a_follow_up_waits_until_the_agent_would_stop(tmp_path: Path) -> None:
    async def scenario() -> None:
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
        conversation, store, record = await build(
            tmp_path, llm, config=make_config(tools=("echo",))
        )

        run = asyncio.create_task(conversation.say("go"))
        await started.wait()
        await conversation.follow_up("and then say goodbye")
        release.set()

        result = await run

        assert result.output == "after the queue"
        assert result.steps == 3
        assert [
            content_text(message.content)
            for message in llm.requests[1]["messages"]
            if message.role == "user"
        ] == ["go"]
        assert [
            content_text(message.content)
            for message in llm.requests[2]["messages"]
            if message.role == "user"
        ] == ["go", "and then say goodbye"]
        assert [entry.message.role for entry in await store.path(record.id)] == [
            "system",
            "user",
            "assistant",
            "toolResult",
            "assistant",
            "user",
            "assistant",
        ]

    asyncio.run(scenario())


def test_steering_a_session_that_is_not_running_is_refused(tmp_path: Path) -> None:
    async def scenario() -> None:
        conversation, _, _ = await build(
            tmp_path, GatedLLM([], asyncio.Event(), asyncio.Event())
        )

        with pytest.raises(NotRunning, match="not running"):
            await conversation.steer("hello")
        with pytest.raises(NotRunning, match="not running"):
            await conversation.follow_up("hello")

    asyncio.run(scenario())


def test_a_cancelled_run_gives_its_queue_back(tmp_path: Path) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        llm = GatedLLM([assistant(TextContent(text="next time"))], started, release)
        conversation, _, _ = await build(tmp_path, llm, config=make_config(tools=()))

        run = asyncio.create_task(conversation.say("go"))
        await started.wait()
        cancelled_input = await conversation.steer("queued but never delivered")
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run

        # The queue is given back, and the message says what happened to it.
        given_back = await conversation.input_state(cancelled_input)
        assert (given_back.status, given_back.reason) == ("unanswered", "aborted")

        with pytest.raises(NotRunning):
            await conversation.steer("too late")

        # The reply the cancelled request never received is still there for the
        # next run; the two questions are read as one message.
        result = await conversation.say("again")

        assert result.output == "next time"
        assert [
            content_text(message.content)
            for message in llm.requests[-1]["messages"]
            if message.role == "user"
        ] == ["go\n\nagain"]

    asyncio.run(scenario())


def test_a_follow_up_that_was_answered_reports_done(tmp_path: Path) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        conversation, _, _ = await build(
            tmp_path,
            GatedLLM(
                [
                    assistant(TextContent(text="first")),
                    assistant(TextContent(text="second")),
                ],
                started,
                release,
            ),
            config=make_config(tools=()),
        )

        run = asyncio.create_task(conversation.say("go"))
        await started.wait()
        input_id = await conversation.follow_up("and then?")
        release.set()
        result = await run

        assert result.output == "second"
        state = await conversation.input_state(input_id)
        assert (state.status, state.reason) == ("done", None)
        assert state.taken_at is not None and state.settled_at is not None

    asyncio.run(scenario())


def test_a_follow_up_the_step_limit_cut_off_says_so(tmp_path: Path) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        conversation, _, _ = await build(
            tmp_path,
            GatedLLM(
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
            ),
            config=make_config(max_steps=2),
        )

        run = asyncio.create_task(conversation.say("go"))
        await started.wait()
        input_id = await conversation.follow_up("one more thing")
        release.set()
        result = await run

        # The run stopped on its step limit without ever polling the queue.
        assert result.stop_reason == "max_steps"
        state = await conversation.input_state(input_id)
        assert (state.status, state.reason) == ("unanswered", "max_steps")
        assert state.content == "one more thing"

    asyncio.run(scenario())


def test_an_input_is_readable_by_the_id_it_was_queued_with(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        conversation, _, _ = await build(
            tmp_path,
            GatedLLM(
                [
                    assistant(TextContent(text="first")),
                    assistant(TextContent(text="second")),
                ],
                started,
                release,
            ),
            config=make_config(tools=()),
        )

        run = asyncio.create_task(conversation.say("go"))
        await started.wait()
        steer_id = await conversation.steer("this way")
        waiting = await conversation.input_state(steer_id)
        assert (waiting.status, waiting.kind) == ("queued", "steering")
        release.set()
        await run

        delivered = await conversation.input_state(steer_id)
        assert (delivered.status, delivered.content) == ("done", "this way")
        with pytest.raises(UnknownInput, match="no input"):
            await conversation.input_state("no-such-input")

    asyncio.run(scenario())


def _tiny_image() -> ImageContent:
    buffer = BytesIO()
    Image.new("RGB", (4, 4), "blue").save(buffer, format="PNG")
    return ImageContent(
        data=base64.b64encode(buffer.getvalue()).decode("ascii"),
        mime_type="image/png",
    )


def test_a_steer_message_can_carry_an_image(tmp_path: Path) -> None:
    async def scenario() -> None:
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
        conversation, _, _ = await build(tmp_path, llm, config=make_config(tools=()))

        run = asyncio.create_task(conversation.say("go"))
        await started.wait()
        await conversation.steer("look", images=[_tiny_image()])
        release.set()
        result = await run

        user = result.messages[2]
        assert [block.type for block in user.content] == ["text", "image"]
        sent = llm.requests[1]["messages"][-1]
        assert [block.type for block in sent.content] == ["text", "image"]

    asyncio.run(scenario())
