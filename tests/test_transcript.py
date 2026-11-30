"""Transcript translation: one finished message in, one appended entry out."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.agent.transcript import Transcript
from app.core.events import MessageEnd, MessageStart, MessageUpdate
from app.core.messages import (
    AssistantMessage,
    Delta,
    TextContent,
    ToolResultMessage,
    UserMessage,
)
from app.store import ContextEditEntry, MessageEntry, project
from app.store.session_file import FileSessionStore
from tests.fakes import FixedClock, SequenceIds, file_store


async def build(
    tmp_path: Path,
) -> tuple[Transcript, FileSessionStore, str]:
    store = file_store(tmp_path / "sessions", ids=SequenceIds("store"))
    record = await store.create(agent="test", cwd=str(tmp_path))
    transcript = Transcript(
        store=store,
        session_id=record.id,
        clock=FixedClock(),
        ids=SequenceIds("entry"),
    )
    return transcript, store, record.id


def test_a_finished_message_is_written_with_the_injected_id(tmp_path: Path) -> None:
    async def scenario() -> None:
        transcript, store, session_id = await build(tmp_path)
        message = UserMessage(content=[TextContent(text="hi")])

        await transcript.handle(MessageEnd(message=message))

        path = await store.path(session_id)
        assert [entry.id for entry in path] == ["entry-1"]
        assert isinstance(path[0], MessageEntry)
        assert path[0].message == message

    asyncio.run(scenario())


def test_nothing_is_written_until_the_message_is_finished(tmp_path: Path) -> None:
    async def scenario() -> None:
        transcript, store, session_id = await build(tmp_path)
        message = AssistantMessage(content=[TextContent(text="hi")])

        await transcript.handle(MessageStart(message=AssistantMessage()))
        await transcript.handle(
            MessageUpdate(message=message, delta=Delta(kind="text", text="hi"))
        )

        assert await store.path(session_id) == []

    asyncio.run(scenario())


def test_a_tool_result_gets_an_entry_like_any_other_message(tmp_path: Path) -> None:
    async def scenario() -> None:
        transcript, store, session_id = await build(tmp_path)
        result = ToolResultMessage(
            tool_call_id="c1", tool_name="echo", content=[TextContent(text="echo: hi")]
        )

        await transcript.handle(MessageEnd(message=result))

        path = await store.path(session_id)
        assert isinstance(path[0], MessageEntry)
        assert path[0].message == result

    asyncio.run(scenario())


def test_the_last_answer_is_remembered_for_a_later_hide(tmp_path: Path) -> None:
    async def scenario() -> None:
        transcript, store, session_id = await build(tmp_path)
        first = AssistantMessage(content=[TextContent(text="too long")])
        second = AssistantMessage(content=[TextContent(text="recovered")])

        await transcript.handle(MessageEnd(message=first))
        await transcript.handle(MessageEnd(message=second))

        path = await store.path(session_id)
        assert transcript.last_assistant_entry_id == path[1].id

    asyncio.run(scenario())


def test_hide_appends_an_edit_that_takes_the_entry_out_of_context(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        transcript, store, session_id = await build(tmp_path)
        message = UserMessage(content=[TextContent(text="hide me")])
        await transcript.handle(MessageEnd(message=message))
        hidden = (await store.path(session_id))[0].id

        await transcript.hide(hidden)

        path = await store.path(session_id)
        assert isinstance(path[-1], ContextEditEntry)
        assert path[-1].target_id == hidden
        assert path[-1].replacement is None
        assert project(path) == []

    asyncio.run(scenario())


def test_a_failed_append_does_not_remember_the_answer_as_written(
    tmp_path: Path,
) -> None:
    class BrokenStore(FileSessionStore):
        async def append(self, session_id, entries):
            raise RuntimeError("disk on fire")

    async def scenario() -> None:
        transcript = Transcript(
            store=BrokenStore(tmp_path / "sessions"),
            session_id="s1",
            ids=SequenceIds("entry"),
        )

        with pytest.raises(RuntimeError, match="disk on fire"):
            await transcript.handle(
                MessageEnd(message=AssistantMessage(content=[TextContent(text="x")]))
            )

        assert transcript.last_assistant_entry_id is None

    asyncio.run(scenario())
