"""The entry points: say continues, fork starts a path below an answer.

These are the rules the store deliberately does not have, so they are checked
at the layer that has them, against the in-memory store (the store rules
themselves are covered separately in `test_session_store.py`).
"""

from __future__ import annotations

import asyncio

import pytest

from app.agent import CannotFork, SessionBusy
from app.agent.session import AgentSession
from app.core.messages import AssistantMessage, TextContent, ToolCallContent
from app.store import EventBus, UnknownSession
from tests.checks import assert_no_question_below_a_question
from tests.fakes import (
    FakeLLM,
    InMemorySessionStore,
    assistant,
    make_config,
    make_registry,
    session_over,
)


def build(
    store: InMemorySessionStore, replies: list[AssistantMessage]
) -> tuple[AgentSession, FakeLLM]:
    llm = FakeLLM(replies)
    loop = session_over(
        store,
        stream_fn=llm,
        tools=make_registry([]),
        events=EventBus(),
    )
    return loop, llm


class BlockingLLM(FakeLLM):
    def __init__(
        self,
        replies: list[AssistantMessage],
        started: asyncio.Event,
        release: asyncio.Event,
    ) -> None:
        super().__init__(replies)
        self._started = started
        self._release = release

    async def __call__(self, request, *, on_delta=None):  # type: ignore[no-untyped-def]
        self._started.set()
        await self._release.wait()
        return await super().__call__(request, on_delta=on_delta)


def test_a_second_turn_in_one_session_is_refused_while_it_runs() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        started = asyncio.Event()
        release = asyncio.Event()
        llm = BlockingLLM(
            [assistant(TextContent(text="one")), assistant(TextContent(text="two"))],
            started,
            release,
        )
        conversation = session_over(
            store,
            stream_fn=llm,
            tools=make_registry([]),
            events=EventBus(),
        )
        config = make_config(tools=())

        first = asyncio.create_task(
            conversation.say(session_id="s1", text="first", config=config)
        )
        await started.wait()

        with pytest.raises(SessionBusy, match="already running"):
            await conversation.say(session_id="s1", text="second", config=config)

        release.set()
        assert (await first).output == "one"

        second = await conversation.say(session_id="s1", text="second", config=config)
        assert second.output == "two"

    asyncio.run(scenario())


def test_say_extends_the_path_it_is_on() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        conversation, _ = build(
            store,
            [
                assistant(TextContent(text="one")),
                assistant(TextContent(text="two")),
            ],
        )
        config = make_config(tools=())

        await conversation.say(session_id="s1", text="first", config=config)
        await conversation.say(session_id="s1", text="second", config=config)

        path = await store.path("s1")
        assert [entry.kind for entry in path] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert [path[-2].parent_id, path[-1].parent_id] == [path[1].id, path[2].id]

    asyncio.run(scenario())


def test_fork_puts_the_new_question_beside_the_path_it_leaves() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        conversation, _ = build(
            store,
            [
                assistant(TextContent(text="the answer")),
                assistant(TextContent(text="the follow-up")),
                assistant(TextContent(text="the other question")),
            ],
        )
        config = make_config(tools=())

        await conversation.say(session_id="s1", text="the question", config=config)
        answer = (await store.path("s1"))[-1].id
        await conversation.say(session_id="s1", text="a follow-up", config=config)
        left_behind = (await store.path("s1"))[-1].id

        await conversation.fork(
            session_id="s1",
            from_entry_id=answer,
            text="the other question",
            config=config,
        )

        # Two questions now hang off the same answer: that is the fork.
        tree = await store.all_entries("s1")
        assert len([entry for entry in tree if entry.parent_id == answer]) == 2

        # The path that was left is unchanged and still readable on its own.
        abandoned = await store.messages("s1", up_to=left_behind)
        assert [message.role for message in abandoned] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert abandoned[-1].text == "the follow-up"

        path = await store.path("s1")
        assert [entry.message.role for entry in path] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert path[-1].message.text == "the other question"

        await assert_no_question_below_a_question(store, "s1")

    asyncio.run(scenario())


def test_fork_refuses_to_start_below_a_question() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        conversation, _ = build(store, [assistant(TextContent(text="an answer"))])
        config = make_config(tools=())

        await conversation.say(session_id="s1", text="the question", config=config)
        question = (await store.path("s1"))[0].id

        with pytest.raises(CannotFork, match="user message"):
            await conversation.fork(
                session_id="s1",
                from_entry_id=question,
                text="a second question",
                config=config,
            )

        # Refusing changed nothing: the session is where it was.
        assert (await store.get("s1")).current_entry_id != question
        assert len(await store.all_entries("s1")) == 2

    asyncio.run(scenario())


def test_fork_refuses_an_answer_that_is_still_calling_tools() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        conversation, _ = build(
            store,
            [
                assistant(
                    TextContent(text="checking"),
                    ToolCallContent(id="c1", name="echo", arguments={"text": "hi"}),
                    stop_reason="tool_use",
                ),
                assistant(TextContent(text="done")),
            ],
        )
        config = make_config(tools=("echo",))

        await conversation.say(session_id="s1", text="do it", config=config)
        tool_call = (await store.path("s1"))[1].id

        with pytest.raises(CannotFork, match="tool call"):
            await conversation.fork(
                session_id="s1",
                from_entry_id=tool_call,
                text="something else",
                config=config,
            )

    asyncio.run(scenario())


def test_fork_refuses_an_entry_from_another_session() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        conversation, _ = build(
            store,
            [
                assistant(TextContent(text="one")),
                assistant(TextContent(text="two")),
            ],
        )
        config = make_config(tools=())

        await conversation.say(session_id="s1", text="first", config=config)
        foreign = (await store.path("s1"))[-1].id

        with pytest.raises(UnknownSession, match="no session"):
            await conversation.fork(
                session_id="s2",
                from_entry_id=foreign,
                text="elsewhere",
                config=config,
            )

    asyncio.run(scenario())


def test_forking_from_an_aborted_answer_is_allowed() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        aborted = assistant(TextContent(text="half an ans"), stop_reason="aborted")
        conversation, llm = build(
            store,
            [aborted, assistant(TextContent(text="a full answer"))],
        )
        config = make_config(tools=())

        await conversation.say(session_id="s1", text="first", config=config)
        aborted_id = (await store.path("s1"))[-1].id

        await conversation.fork(
            session_id="s1",
            from_entry_id=aborted_id,
            text="ask it differently",
            config=config,
        )

        sent = llm.requests[-1]["messages"]
        assert [message.role for message in sent] == ["system", "user", "user"]

    asyncio.run(scenario())
