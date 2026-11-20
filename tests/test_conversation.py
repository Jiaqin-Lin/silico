"""The entry points: say continues, fork starts a path below an answer.

These are the rules the store deliberately does not have, so they are checked
at the layer that has them, against the in-memory store (the store rules
themselves are covered separately in `test_session_store.py`).
"""

from __future__ import annotations

import asyncio

import pytest

from app.agent import CannotFork, Conversation, SessionBusy
from app.agent.loop import AgentLoop
from app.core.messages import AssistantMessage, TextContent, ToolCallContent
from app.infra.events import EventBus
from app.infra.session import UnknownSession
from tests.checks import assert_no_question_below_a_question
from tests.fakes import (
    FakeLLM,
    InMemorySessionStore,
    assistant,
    make_profile,
    make_registry,
)


def build(
    store: InMemorySessionStore, replies: list[AssistantMessage]
) -> tuple[Conversation, FakeLLM]:
    llm = FakeLLM(replies)
    loop = AgentLoop(
        llm=llm,
        tools=make_registry([]),
        events=EventBus(),
        store=store,
    )
    return Conversation(loop=loop, store=store), llm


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

    async def complete(self, messages, tools=None, **kwargs):  # type: ignore[no-untyped-def]
        self._started.set()
        await self._release.wait()
        return await super().complete(messages, tools, **kwargs)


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
        conversation = Conversation(
            loop=AgentLoop(
                llm=llm,
                tools=make_registry([]),
                events=EventBus(),
                store=store,
            ),
            store=store,
        )
        profile = make_profile(tools=())

        first = asyncio.create_task(
            conversation.say(session_id="s1", text="first", profile=profile)
        )
        await started.wait()

        with pytest.raises(SessionBusy, match="already running"):
            await conversation.say(session_id="s1", text="second", profile=profile)

        release.set()
        assert (await first).output == "one"

        second = await conversation.say(session_id="s1", text="second", profile=profile)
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
        profile = make_profile(tools=())

        await conversation.say(session_id="s1", text="first", profile=profile)
        await conversation.say(session_id="s1", text="second", profile=profile)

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
        profile = make_profile(tools=())

        await conversation.say(session_id="s1", text="the question", profile=profile)
        answer = (await store.path("s1"))[-1].id
        await conversation.say(session_id="s1", text="a follow-up", profile=profile)
        left_behind = (await store.path("s1"))[-1].id

        await conversation.fork(
            session_id="s1",
            from_entry_id=answer,
            text="the other question",
            profile=profile,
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
        profile = make_profile(tools=())

        await conversation.say(session_id="s1", text="the question", profile=profile)
        question = (await store.path("s1"))[0].id

        with pytest.raises(CannotFork, match="user message"):
            await conversation.fork(
                session_id="s1",
                from_entry_id=question,
                text="a second question",
                profile=profile,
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
        profile = make_profile(tools=("echo",))

        await conversation.say(session_id="s1", text="do it", profile=profile)
        tool_call = (await store.path("s1"))[1].id

        with pytest.raises(CannotFork, match="tool call"):
            await conversation.fork(
                session_id="s1",
                from_entry_id=tool_call,
                text="something else",
                profile=profile,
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
        profile = make_profile(tools=())

        await conversation.say(session_id="s1", text="first", profile=profile)
        foreign = (await store.path("s1"))[-1].id

        with pytest.raises(UnknownSession, match="no session"):
            await conversation.fork(
                session_id="s2",
                from_entry_id=foreign,
                text="elsewhere",
                profile=profile,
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
        profile = make_profile(tools=())

        await conversation.say(session_id="s1", text="first", profile=profile)
        aborted_id = (await store.path("s1"))[-1].id

        await conversation.fork(
            session_id="s1",
            from_entry_id=aborted_id,
            text="ask it differently",
            profile=profile,
        )

        sent = llm.requests[-1]["messages"]
        assert [message.role for message in sent] == ["system", "user", "user"]

    asyncio.run(scenario())
