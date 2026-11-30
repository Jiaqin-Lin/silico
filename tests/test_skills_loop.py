import asyncio
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.agent.skills import UnknownSkill
from app.core.messages import (
    AssistantMessage,
    SystemMessage,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
    content_text,
)
from app.core.tools import ToolRegistry, read_tool
from tests.fakes import (
    FakeLLM,
    assistant,
    file_store,
    make_config,
    session_for,
)
from tests.test_skills import write_skill


async def build(
    tmp_path: Path,
    replies: list[AssistantMessage],
    tools=(read_tool,),
    skills_root: Path | None = None,
    config=None,
):  # type: ignore[no-untyped-def]
    store = file_store(tmp_path / "sessions")
    record = await store.create(agent="test", cwd=str(tmp_path))
    llm = FakeLLM(replies)
    loop = session_for(
        store,
        record,
        llm,
        tools=ToolRegistry(list(tools)),
        skills_root=skills_root,
        config=config,
    )
    return loop, llm, store, record


def test_a_visible_skill_adds_read_and_the_catalog(tmp_path: Path) -> None:
    async def scenario() -> None:
        write_skill(
            tmp_path / "pdf-tools",
            name="pdf-tools",
            description="Extract text from PDFs.",
        )
        loop, llm, _, _ = await build(
            tmp_path,
            [assistant(TextContent(text="ok"))],
            skills_root=tmp_path,
            config=make_config(tools=(), skills=["pdf-tools"]),
        )

        await loop.say("hi")

        request = llm.requests[0]
        system = request["messages"][0]
        assert isinstance(system, SystemMessage)
        assert "<available_skills>" in system.content
        assert "<name>pdf-tools</name>" in system.content
        assert [spec["function"]["name"] for spec in request["tools"]] == ["read"]

    asyncio.run(scenario())


def test_config_skill_paths_resolve_against_the_skills_root(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        skill_path = write_skill(
            tmp_path / "coding" / "code-review",
            name="code-review",
            description="Review a diff.",
            body="# Code review\n\nFind blockers.",
        )
        loop, llm, _, _ = await build(
            tmp_path,
            [assistant(TextContent(text="ok"))],
            skills_root=tmp_path,
            config=make_config(tools=(), skills=["coding/code-review"]),
        )

        await loop.say("review this")

        system = llm.requests[0]["messages"][0]
        assert isinstance(system, SystemMessage)
        assert "<name>code-review</name>" in system.content
        assert str(skill_path.resolve()) in system.content

    asyncio.run(scenario())


def test_the_model_can_load_a_skill_with_read(tmp_path: Path) -> None:
    async def scenario() -> None:
        skill_path = write_skill(
            tmp_path / "pdf-tools",
            name="pdf-tools",
            description="Extract text from PDFs.",
            body="# PDF tools\n\nRead the reference first.",
        )
        loop, llm, _, _ = await build(
            tmp_path,
            [
                assistant(
                    ToolCallContent(
                        id="call-1",
                        name="read",
                        arguments={"path": str(skill_path)},
                    )
                ),
                assistant(TextContent(text="done")),
            ],
            skills_root=tmp_path,
            config=make_config(tools=(), skills=["pdf-tools"]),
        )

        result = await loop.say("extract the pdf")

        assert result.stop_reason == "completed"
        second_request = llm.requests[1]["messages"]
        tool_result = next(
            message
            for message in second_request
            if isinstance(message, ToolResultMessage)
        )
        assert "# PDF tools" in content_text(tool_result.content)
        assert "Read the reference first." in content_text(tool_result.content)

    asyncio.run(scenario())


def test_a_disabled_skill_is_hidden_but_can_be_invoked(tmp_path: Path) -> None:
    async def scenario() -> None:
        write_skill(
            tmp_path / "hidden",
            name="hidden",
            description="Only by command.",
            disable_model_invocation=True,
            body="# Hidden\n\nPrivate instructions.",
        )
        loop, llm, store, record = await build(
            tmp_path,
            [assistant(TextContent(text="ok"))],
            skills_root=tmp_path,
            config=make_config(tools=(), skills=["hidden"]),
        )

        await loop.say("do the thing", skill="hidden")

        system = llm.requests[0]["messages"][0]
        assert isinstance(system, SystemMessage)
        assert "<available_skills>" not in system.content
        assert llm.requests[0]["tools"] == []

        user = llm.requests[0]["messages"][1]
        assert isinstance(user, UserMessage)
        assert content_text(user.content).startswith('<skill name="hidden"')
        assert "# Hidden\n\nPrivate instructions." in content_text(user.content)
        assert content_text(user.content).endswith("do the thing")

        path = await store.path(record.id)
        assert isinstance(path[0].message, UserMessage)
        assert path[0].message.content == user.content

    asyncio.run(scenario())


def test_an_unknown_explicit_skill_is_refused(tmp_path: Path) -> None:
    async def scenario() -> None:
        write_skill(tmp_path / "known", name="known", description="Known.")
        loop, llm, _, _ = await build(
            tmp_path,
            [assistant(TextContent(text="never"))],
            skills_root=tmp_path,
            config=make_config(tools=(), skills=["known"]),
        )

        with pytest.raises(UnknownSkill, match="unknown skill 'missing'"):
            await loop.say("hi", skill="missing")

        assert llm.requests == []

    asyncio.run(scenario())


def test_conversation_passes_an_explicit_skill_through(tmp_path: Path) -> None:
    async def scenario() -> None:
        write_skill(
            tmp_path / "known",
            name="known",
            description="Known.",
            body="# Known\n\nInstructions.",
        )
        loop, llm, _, _ = await build(
            tmp_path,
            [assistant(TextContent(text="ok"))],
            skills_root=tmp_path,
            config=make_config(tools=(), skills=["known"]),
        )

        await loop.say("go", skill="known")

        user = llm.requests[0]["messages"][1]
        assert isinstance(user, UserMessage)
        assert '<skill name="known"' in content_text(user.content)
        assert content_text(user.content).endswith("go")

    asyncio.run(scenario())


@pytest.mark.parametrize("path", ["/tmp/skill", "../skill", "~/skill", "@skill"])
def test_config_skill_paths_must_be_relative(path: str) -> None:
    with pytest.raises(ValidationError, match="relative to the skills directory"):
        make_config(tools=(), skills=[path])


def test_skills_without_a_root_are_refused(tmp_path: Path) -> None:
    async def scenario() -> None:
        write_skill(tmp_path / "known", name="known", description="Known.")
        loop, llm, _, _ = await build(
            tmp_path,
            [assistant(TextContent(text="never"))],
            config=make_config(tools=(), skills=["known"]),
        )

        with pytest.raises(ValueError, match="skills dir"):
            await loop.say("hi")

        assert llm.requests == []

    asyncio.run(scenario())


def test_a_config_without_skills_keeps_the_plain_prompt(tmp_path: Path) -> None:
    async def scenario() -> None:
        loop, llm, _, _ = await build(
            tmp_path,
            [assistant(TextContent(text="ok"))],
            config=make_config(tools=()),
        )

        await loop.say("hi")

        system = llm.requests[0]["messages"][0]
        assert isinstance(system, SystemMessage)
        assert system.content == "You are a test agent."
        assert llm.requests[0]["tools"] == []

    asyncio.run(scenario())
