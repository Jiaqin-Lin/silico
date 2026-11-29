"""The composition root builds something that really runs, without a database."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import get_type_hints

from app.agent import AgentCatalog
from app.bootstrap import Runtime, build_runtime
from app.core.messages import Delta, TextContent
from app.store import SessionReader
from tests.fakes import (
    StreamingFakeLLM,
    assistant,
    make_config,
    make_registry,
)


def test_the_runtime_publishes_a_read_only_view_of_the_store() -> None:
    assert get_type_hints(Runtime)["store"] is SessionReader


def test_a_runtime_answers_and_writes_a_session_file(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime = await build_runtime(
            sessions_dir=tmp_path / "sessions",
            llm=StreamingFakeLLM(
                [assistant(TextContent(text="hello back"))],
                [Delta(kind="text", text="hello "), Delta(kind="text", text="back")],
            ),
            tools=make_registry([]),
            agents=AgentCatalog([make_config()]),
        )

        try:
            session = await runtime.registry.create(agent_id="test", cwd=str(tmp_path))
            result = await session.say("hello")

            assert result.output == "hello back"
            assert [
                entry.message.role for entry in await runtime.store.path(session.id)
            ] == ["system", "user", "assistant"]
            assert len(list((tmp_path / "sessions").rglob("*.jsonl"))) == 1
        finally:
            await runtime.close()

    asyncio.run(scenario())


def test_a_second_runtime_reopens_the_session_and_continues(tmp_path: Path) -> None:
    async def scenario() -> None:
        sessions = tmp_path / "sessions"
        first = await build_runtime(
            sessions_dir=sessions,
            llm=StreamingFakeLLM([assistant(TextContent(text="first answer"))], []),
            tools=make_registry([]),
            agents=AgentCatalog([make_config(tools=())]),
        )
        session = await first.registry.create(agent_id="test", cwd=str(tmp_path))
        await session.say("first question")
        session_id = session.id
        await first.close()

        second = await build_runtime(
            sessions_dir=sessions,
            llm=StreamingFakeLLM([assistant(TextContent(text="second answer"))], []),
            tools=make_registry([]),
            agents=AgentCatalog([make_config(tools=())]),
        )
        try:
            reopened = await second.registry.open(
                cwd=str(tmp_path), session_id=session_id
            )
            result = await reopened.say("second question")

            assert result.output == "second answer"
            assert result.session_id == session_id
        finally:
            await second.close()

    asyncio.run(scenario())


def test_the_runtime_only_exposes_files_and_the_registry(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime = await build_runtime(
            sessions_dir=tmp_path / "sessions",
            llm=StreamingFakeLLM([], []),
            tools=make_registry([]),
            agents=AgentCatalog([make_config()]),
        )
        try:
            assert isinstance(runtime, Runtime)
            assert runtime.registry._store is runtime.store
            assert runtime.agents.list()[0].id == "test"
        finally:
            await runtime.close()

    asyncio.run(scenario())
