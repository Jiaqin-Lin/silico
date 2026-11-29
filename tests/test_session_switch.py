"""The entry points: `say` continues, `tree` starts a path below an answer."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.agent import NotABranchPoint, SessionBusy
from app.core.messages import TextContent, ToolCallContent, UserMessage
from app.store import UnknownEntry
from tests.checks import assert_no_question_below_a_question
from tests.fakes import (
    FakeLLM,
    assistant,
    entries,
    file_store,
    make_config,
    make_registry,
    new_session,
    session_for,
)


def test_say_extends_the_path_it_is_on(tmp_path: Path) -> None:
    async def scenario() -> None:
        session, _, store = await new_session(
            tmp_path,
            [assistant(TextContent(text="one")), assistant(TextContent(text="two"))],
            tools=make_registry([]),
        )
        config = make_config(tools=())

        await session.say("first", config=config)
        await session.say("second", config=config)

        path = await store.path(session.id)
        assert [entry.message.role for entry in path] == [
            "system",
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert [path[-2].parent_id, path[-1].parent_id] == [path[2].id, path[3].id]

    asyncio.run(scenario())


def test_tree_puts_the_new_question_beside_the_path_it_leaves(tmp_path: Path) -> None:
    async def scenario() -> None:
        session, _, store = await new_session(
            tmp_path,
            [
                assistant(TextContent(text="the answer")),
                assistant(TextContent(text="the follow-up")),
                assistant(TextContent(text="the other question")),
            ],
            tools=make_registry([]),
        )
        config = make_config(tools=())

        await session.say("the question", config=config)
        answer = (await store.path(session.id))[-1].id
        await session.say("a follow-up", config=config)
        left_behind = (await store.path(session.id))[-1].id

        await session.tree(
            from_entry_id=answer,
            text="the other question",
            config=config,
        )

        # Two questions now hang off the same answer: that is the tree.
        path = await store.path(session.id)
        abandoned = await store.path(session.id, up_to=left_behind)
        both = {entry.id: entry for entry in [*abandoned, *path]}
        assert len([entry for entry in both.values() if entry.parent_id == answer]) == 2
        assert [entry.message.role for entry in path] == [
            "system",
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert path[-1].message.text == "the other question"

        # The abandoned branch is still readable on its own.
        assert abandoned[-1].message.text == "the follow-up"

        await assert_no_question_below_a_question(store, session.id)

    asyncio.run(scenario())


def test_tree_refuses_to_start_below_a_question(tmp_path: Path) -> None:
    async def scenario() -> None:
        session, _, store = await new_session(
            tmp_path,
            [assistant(TextContent(text="an answer"))],
            tools=make_registry([]),
        )
        config = make_config(tools=())

        await session.say("the question", config=config)
        question = (await store.path(session.id))[1].id
        leaf = await store.leaf(session.id)

        with pytest.raises(NotABranchPoint, match="user message"):
            await session.tree(
                from_entry_id=question,
                text="a second question",
                config=config,
            )

        # Refusing changed nothing: the leaf is where it was.
        assert await store.leaf(session.id) == leaf
        assert len(await store.path(session.id)) == 3

    asyncio.run(scenario())


def test_tree_refuses_an_answer_that_is_still_calling_tools(tmp_path: Path) -> None:
    async def scenario() -> None:
        session, _, store = await new_session(
            tmp_path,
            [
                assistant(
                    TextContent(text="checking"),
                    ToolCallContent(id="c1", name="echo", arguments={"text": "hi"}),
                    stop_reason="tool_use",
                ),
                assistant(TextContent(text="done")),
            ],
            tools=make_registry([]),
        )
        config = make_config(tools=("echo",))

        await session.say("do it", config=config)
        tool_call = next(
            entry
            for entry in await store.path(session.id)
            if entry.type == "message"
            and entry.message.role == "assistant"
            and entry.message.tool_calls
        ).id

        with pytest.raises(NotABranchPoint, match="tool call"):
            await session.tree(
                from_entry_id=tool_call,
                text="something else",
                config=config,
            )

    asyncio.run(scenario())


def test_tree_refuses_an_entry_from_another_session(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        first = await store.create(agent="test", cwd=str(tmp_path))
        second = await store.create(agent="test", cwd=str(tmp_path))
        await store.append(first.id, entries(UserMessage(content="hi")))
        session = session_for(
            store,
            first,
            FakeLLM([assistant(TextContent(text="one"))]),
            tools=make_registry([]),
        )
        config = make_config(tools=())
        await session.say("first", config=config)
        foreign = (await store.path(first.id))[-1].id

        other = session_for(
            store,
            second,
            FakeLLM([assistant(TextContent(text="two"))]),
            tools=make_registry([]),
        )
        with pytest.raises(UnknownEntry, match="not in session"):
            await other.tree(
                from_entry_id=foreign,
                text="elsewhere",
                config=config,
            )

    asyncio.run(scenario())


def test_treeing_from_an_aborted_answer_is_allowed(tmp_path: Path) -> None:
    async def scenario() -> None:
        aborted = assistant(TextContent(text="half an ans"), stop_reason="aborted")
        session, llm, store = await new_session(
            tmp_path,
            [aborted, assistant(TextContent(text="a full answer"))],
            tools=make_registry([]),
        )
        config = make_config(tools=())

        await session.say("first", config=config)
        aborted_id = (await store.path(session.id))[-1].id

        await session.tree(
            from_entry_id=aborted_id,
            text="ask it differently",
            config=config,
        )

        sent = llm.requests[-1]["messages"]
        assert [message.role for message in sent] == ["system", "user"]
        assert sent[1].content == "first\n\nask it differently"

    asyncio.run(scenario())


def test_a_second_turn_in_one_session_is_refused_while_it_runs(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        class BlockingLLM(FakeLLM):
            async def __call__(self, request, *, on_delta=None):  # type: ignore[no-untyped-def]
                self.requests.append(
                    {
                        "messages": list(request.messages),
                        "tools": request.tools,
                        "model": request.options.model,
                        "temperature": request.options.temperature,
                        "max_tokens": request.options.max_tokens,
                        "thinking_level": request.options.thinking_level,
                        "on_delta": on_delta,
                    }
                )
                started.set()
                await release.wait()
                return self._replies.pop(0)

        llm = BlockingLLM(
            [assistant(TextContent(text="one")), assistant(TextContent(text="two"))]
        )
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        session = session_for(store, record, llm, tools=make_registry([]))
        config = make_config(tools=())

        first = asyncio.create_task(session.say("first", config=config))
        await started.wait()

        with pytest.raises(SessionBusy, match="already running"):
            await session.say("second", config=config)

        release.set()
        assert (await first).output == "one"

        second = await session.say("second", config=config)
        assert second.output == "two"

    asyncio.run(scenario())
