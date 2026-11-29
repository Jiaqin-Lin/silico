"""The file is the session: identity, reopening, locks, and crash repair."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.agent import AgentCatalog
from app.agent.registry import SessionRegistry
from app.agent.session import INTERRUPTED_TOOL_RESULT
from app.core.messages import (
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
)
from app.core.tools import ToolRegistry, read_tool
from app.store import (
    SessionLocked,
    UnknownSession,
    encode_cwd,
)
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


def session_files(tmp_path: Path, cwd: str) -> list[Path]:
    return sorted((tmp_path / "sessions" / encode_cwd(cwd)).glob("*.jsonl"))


def test_the_id_in_memory_the_header_and_the_file_name_agree(tmp_path: Path) -> None:
    async def scenario() -> None:
        session, _, _ = await new_session(
            tmp_path,
            [assistant(TextContent(text="hello"))],
            tools=make_registry([]),
            config=make_config(tools=()),
        )

        await session.say("hi")

        files = session_files(tmp_path, str(tmp_path))
        assert len(files) == 1
        assert files[0].name.endswith(f"_{session.id}.jsonl")
        header = json.loads(files[0].read_text(encoding="utf-8").splitlines()[0])
        assert header["type"] == "session"
        assert header["version"] == 1
        assert header["id"] == session.id
        assert header["cwd"] == str(tmp_path)
        assert header["agent"] == "test"

    asyncio.run(scenario())


def test_a_restart_reopens_the_session_and_continues_it(tmp_path: Path) -> None:
    async def scenario() -> None:
        session, _, store = await new_session(
            tmp_path,
            [assistant(TextContent(text="first answer"))],
            tools=make_registry([]),
            config=make_config(tools=()),
        )
        await session.say("first question")
        session_id = session.id
        await store.close()

        reopened_store = file_store(tmp_path / "sessions")
        llm = FakeLLM([assistant(TextContent(text="second answer"))])
        registry = SessionRegistry(
            store=reopened_store,
            agents=AgentCatalog([make_config(tools=())]),
            stream_fn=llm,
            tools=make_registry([]),
        )
        reopened = await registry.open(cwd=str(tmp_path), session_id=session_id)

        result = await reopened.say("second question")

        assert result.output == "second answer"
        sent = llm.requests[0]["messages"]
        assert [message.role for message in sent] == [
            "system",
            "user",
            "assistant",
            "user",
        ]
        assert sent[1].content == "first question"
        assert sent[2].text == "first answer"
        assert [
            entry.message.role for entry in await reopened_store.path(session_id)
        ] == [
            "system",
            "user",
            "assistant",
            "user",
            "assistant",
        ]

    asyncio.run(scenario())


def test_opening_the_same_session_twice_returns_one_object(tmp_path: Path) -> None:
    async def scenario() -> None:
        session, _, store = await new_session(
            tmp_path,
            [assistant(TextContent(text="hello"))],
            tools=make_registry([]),
            config=make_config(tools=()),
        )
        await session.say("hi")
        registry = SessionRegistry(
            store=store,
            agents=AgentCatalog([make_config(tools=())]),
            stream_fn=FakeLLM([]),
            tools=make_registry([]),
        )

        first, second = await asyncio.gather(
            registry.open(cwd=str(tmp_path), session_id=session.id),
            registry.open(cwd=str(tmp_path), session_id=session.id),
        )

        assert first is second

    asyncio.run(scenario())


def test_a_session_only_opens_in_the_workspace_it_belongs_to(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        session, _, store = await new_session(
            tmp_path,
            [assistant(TextContent(text="hello"))],
            tools=make_registry([]),
            config=make_config(tools=()),
        )
        await session.say("hi")
        other = tmp_path / "elsewhere"
        other.mkdir()
        registry = SessionRegistry(
            store=store,
            agents=AgentCatalog([make_config(tools=())]),
            stream_fn=FakeLLM([]),
            tools=make_registry([]),
        )

        with pytest.raises(UnknownSession, match="no session"):
            await registry.open(cwd=str(other), session_id=session.id)

    asyncio.run(scenario())


def test_a_second_store_cannot_open_the_same_file(tmp_path: Path) -> None:
    async def scenario() -> None:
        session, _, _ = await new_session(
            tmp_path,
            [assistant(TextContent(text="hello"))],
            tools=make_registry([]),
            config=make_config(tools=()),
        )
        await session.say("hi")

        second = file_store(tmp_path / "sessions")

        with pytest.raises(SessionLocked):
            await second.find(cwd=str(tmp_path), session_id=session.id)

    asyncio.run(scenario())


def test_a_crashed_tool_round_is_completed_on_the_next_say(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        await store.append(record.id, entries(UserMessage(content="do both")))
        await store.append(
            record.id,
            entries(
                assistant(
                    ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
                    ToolCallContent(id="c2", name="echo", arguments={"text": "b"}),
                    stop_reason="tool_use",
                )
            ),
        )
        # The process died after writing c1's result.
        await store.append(
            record.id,
            entries(
                ToolResultMessage(tool_call_id="c1", tool_name="echo", content="a")
            ),
        )

        session = session_for(
            store,
            record,
            FakeLLM([assistant(TextContent(text="carried on"))]),
            tools=make_registry([]),
            config=make_config(),
        )
        await session.say("carry on")

        repaired = [
            entry.message
            for entry in await store.path(record.id)
            if isinstance(entry.message, ToolResultMessage)
        ]
        assert len(repaired) == 2
        assert repaired[-1].tool_call_id == "c2"
        assert repaired[-1].is_error is True
        assert repaired[-1].content == INTERRUPTED_TOOL_RESULT
        assert repaired[-1].details is None

    asyncio.run(scenario())


def test_a_half_written_last_line_is_dropped_and_its_round_repaired(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        await store.append(record.id, entries(UserMessage(content="do both")))
        await store.append(
            record.id,
            entries(
                assistant(
                    ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
                    ToolCallContent(id="c2", name="echo", arguments={"text": "b"}),
                    stop_reason="tool_use",
                )
            ),
        )
        await store.append(
            record.id,
            entries(
                ToolResultMessage(tool_call_id="c1", tool_name="echo", content="a")
            ),
        )
        await store.close()

        path = session_files(tmp_path, str(tmp_path))[0]
        data = path.read_bytes()
        # Cut the last entry in half, as a crash mid-write would.
        lines = data.split(b"\n")
        last = lines[-2]
        path.write_bytes(data[: len(data) - len(last) - 1] + last[: len(last) // 2])

        reopened_store = file_store(tmp_path / "sessions")
        reopened = await reopened_store.find(cwd=str(tmp_path), session_id=record.id)
        assert reopened is not None
        session = session_for(
            reopened_store,
            reopened,
            FakeLLM([assistant(TextContent(text="carried on"))]),
            tools=make_registry([]),
            config=make_config(),
        )

        await session.say("carry on")

        repaired = [
            entry.message
            for entry in await reopened_store.path(record.id)
            if isinstance(entry.message, ToolResultMessage)
        ]
        assert {message.tool_call_id for message in repaired} == {"c1", "c2"}
        assert all(
            message.content == INTERRUPTED_TOOL_RESULT and message.is_error
            for message in repaired
        )

    asyncio.run(scenario())


def test_rename_is_what_list_shows(tmp_path: Path) -> None:
    async def scenario() -> None:
        session, _, store = await new_session(
            tmp_path, [assistant(TextContent(text="hello"))], tools=make_registry([])
        )

        await session.rename("文献综述")

        records = await store.list(cwd=str(tmp_path))
        assert [record.name for record in records] == ["文献综述"]

    asyncio.run(scenario())


def test_set_thinking_level_changes_the_next_request(tmp_path: Path) -> None:
    async def scenario() -> None:
        session, llm, _ = await new_session(
            tmp_path,
            [
                assistant(TextContent(text="one")),
                assistant(TextContent(text="two")),
                assistant(TextContent(text="three")),
            ],
            tools=make_registry([]),
            config=make_config(tools=()),
        )

        await session.say("first")
        assert llm.requests[0]["thinking_level"] is None

        await session.set_thinking_level("high")
        await session.say("second")
        assert llm.requests[1]["thinking_level"] == "high"

        await session.set_thinking_level("off")
        await session.say("third")
        assert llm.requests[2]["thinking_level"] == "off"

    asyncio.run(scenario())


def test_the_config_thinking_level_is_the_initial_value(tmp_path: Path) -> None:
    async def scenario() -> None:
        session, llm, _ = await new_session(
            tmp_path,
            [assistant(TextContent(text="hello"))],
            tools=make_registry([]),
            config=make_config(tools=(), thinking_level="minimal"),
        )

        await session.say("hi")

        assert llm.requests[0]["thinking_level"] == "minimal"

    asyncio.run(scenario())


def test_a_tool_resolves_paths_against_the_header_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "note.txt").write_text("from the workspace", encoding="utf-8")
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)

        session, llm, _ = await new_session(
            tmp_path,
            [
                assistant(
                    ToolCallContent(
                        id="c1", name="read", arguments={"path": "note.txt"}
                    ),
                    stop_reason="tool_use",
                ),
                assistant(TextContent(text="I read it")),
            ],
            tools=ToolRegistry([read_tool]),
            cwd=str(workspace),
            config=make_config(tools=("read",)),
        )

        await session.say("read note.txt")

        tool_result = next(
            message
            for message in llm.requests[1]["messages"]
            if message.role == "toolResult"
        )
        assert "from the workspace" in tool_result.content

    asyncio.run(scenario())
