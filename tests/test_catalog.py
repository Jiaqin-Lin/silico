"""The catalog turns shipped YAML into the agents a session can name."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.agent import AgentCatalog, UnknownAgent
from app.agent.registry import SessionRegistry
from app.agent.session import AgentSession
from app.agent.skills import load_skills
from app.core.messages import TextContent, UserMessage
from app.core.tools import bash_tool, edit_tool, read_tool, write_tool
from app.resources import resources_root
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


def write_agent(
    path: Path,
    *,
    agent_id: str,
    name: str,
    description: str = "",
    hidden: bool = False,
) -> None:
    """Write the smallest valid agent definition."""
    description_line = f'description: "{description}"\n' if description else ""
    hidden_line = "hidden: true\n" if hidden else ""
    path.write_text(
        f"id: {agent_id}\n"
        f"name: {name}\n"
        f"{description_line}"
        f"{hidden_line}"
        "system_prompt: Answer briefly.\n",
        encoding="utf-8",
    )


def test_a_directory_of_yaml_files_becomes_a_sorted_catalog(tmp_path: Path) -> None:
    write_agent(tmp_path / "writer.yaml", agent_id="writer", name="Writer")
    write_agent(
        tmp_path / "coder.yml",
        agent_id="coder",
        name="Coder",
        description="Writes code.",
    )

    catalog = AgentCatalog.from_directory(tmp_path)

    assert [(item.id, item.name, item.description) for item in catalog.list()] == [
        ("coder", "Coder", "Writes code."),
        ("writer", "Writer", ""),
    ]
    assert catalog.get("coder").system_prompt == "Answer briefly."


def test_a_hidden_agent_is_not_offered_but_still_resolves(tmp_path: Path) -> None:
    write_agent(tmp_path / "offered.yaml", agent_id="offered", name="Offered")
    write_agent(
        tmp_path / "retired.yaml",
        agent_id="retired",
        name="Retired",
        hidden=True,
    )

    catalog = AgentCatalog.from_directory(tmp_path)

    assert [item.id for item in catalog.list()] == ["offered"]
    assert catalog.get("retired").name == "Retired"


def test_a_duplicate_id_is_rejected(tmp_path: Path) -> None:
    write_agent(tmp_path / "one.yaml", agent_id="same", name="One")
    write_agent(tmp_path / "two.yaml", agent_id="same", name="Two")

    with pytest.raises(ValueError, match="defined more than once"):
        AgentCatalog.from_directory(tmp_path)


def test_an_invalid_definition_names_the_file(tmp_path: Path) -> None:
    (tmp_path / "broken.yaml").write_text("name: Broken\n", encoding="utf-8")

    with pytest.raises(ValueError, match="broken.yaml"):
        AgentCatalog.from_directory(tmp_path)


def test_an_empty_directory_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no agent definitions"):
        AgentCatalog.from_directory(tmp_path)


def test_a_missing_directory_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not a directory"):
        AgentCatalog.from_directory(tmp_path / "missing")


def test_get_names_the_agents_that_do_exist() -> None:
    catalog = AgentCatalog([make_config(agent_id="coder", name="Coder")])

    with pytest.raises(UnknownAgent, match="available agents: coder"):
        catalog.get("writer")


def test_the_builtin_catalog_covers_its_agents_skills_and_tools() -> None:
    catalog = AgentCatalog.from_directory(resources_root() / "agents")
    skills_root = resources_root() / "skills"
    tool_names = {tool.name for tool in (read_tool, write_tool, edit_tool, bash_tool)}

    for summary in catalog.list():
        agent = catalog.get(summary.id)
        assert set(agent.tools) <= tool_names
        loaded = load_skills(agent.skills, cwd=skills_root)
        assert loaded.diagnostics == []
        if agent.skills:
            assert loaded.skills


def test_create_refuses_an_agent_id_this_build_does_not_have(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        registry = SessionRegistry(
            store=store,
            agents=AgentCatalog([make_config(agent_id="coder", name="Coder")]),
            stream_fn=FakeLLM([]),
            tools=make_registry([]),
        )

        with pytest.raises(UnknownAgent, match="unknown agent 'writer'"):
            await registry.create(agent_id="writer", cwd=str(tmp_path))

        assert await store.list(cwd=str(tmp_path)) == []

    asyncio.run(scenario())


def test_an_old_session_stays_readable_when_its_agent_is_gone(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="retired", cwd=str(tmp_path))
        await store.append(
            record.id, entries(UserMessage(content=[TextContent(text="earlier")]))
        )
        llm = FakeLLM([])
        registry = SessionRegistry(
            store=store,
            agents=AgentCatalog([make_config()]),
            stream_fn=llm,
            tools=make_registry([]),
        )

        session = await registry.open(cwd=str(tmp_path), session_id=record.id)

        assert session.agent_id == "retired"
        assert [entry.type for entry in await store.path(record.id)] == ["message"]
        with pytest.raises(UnknownAgent, match="history can be read"):
            await session.say("continue")
        assert llm.requests == []

    asyncio.run(scenario())


def test_the_run_reports_the_agent_id_not_the_display_name(tmp_path: Path) -> None:
    async def scenario() -> None:
        session, _, _ = await new_session(
            tmp_path,
            [assistant(TextContent(text="ok"))],
            tools=make_registry([]),
            config=make_config(agent_id="coder", name="Coder"),
        )

        result = await session.say("hi")

        assert result.agent == "coder"
        assert session.agent_id == "coder"

    asyncio.run(scenario())


def test_a_session_refuses_a_config_for_another_agent(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="coder", cwd=str(tmp_path))

        with pytest.raises(ValueError, match="does not match session"):
            session_for(store, record, FakeLLM([]), config=make_config())

        assert isinstance(
            session_for(
                store,
                record,
                FakeLLM([]),
                config=make_config(agent_id="coder"),
            ),
            AgentSession,
        )

    asyncio.run(scenario())
