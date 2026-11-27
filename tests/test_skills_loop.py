import asyncio
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.agent import AgentLoop, Conversation
from app.agent.skills import UnknownSkill
from app.core.messages import (
    SystemMessage,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
)
from app.core.tools import ToolRegistry, read_tool
from tests.fakes import FakeLLM, InMemorySessionStore, assistant, make_bus, make_profile
from tests.test_skills import write_skill


def build(replies, tools=(read_tool,), skills_root: Path | None = None):
    store = InMemorySessionStore()
    events = []
    llm = FakeLLM(replies)
    loop = AgentLoop(
        llm=llm,
        tools=ToolRegistry(tools),
        events=make_bus(events),
        store=store,
        skills_root=skills_root,
    )
    return loop, llm, store, events


def test_a_visible_skill_adds_read_and_the_catalog(tmp_path: Path) -> None:
    async def scenario() -> None:
        write_skill(
            tmp_path / "pdf-tools",
            name="pdf-tools",
            description="Extract text from PDFs.",
        )
        loop, llm, _, events = build(
            [assistant(TextContent(text="ok"))], skills_root=tmp_path
        )

        await loop.run(
            session_id="s1",
            user_input="hi",
            profile=make_profile(tools=(), skills=["pdf-tools"]),
        )

        request = llm.requests[0]
        system = request["messages"][0]
        assert isinstance(system, SystemMessage)
        assert "<available_skills>" in system.content
        assert "<name>pdf-tools</name>" in system.content
        assert [spec["function"]["name"] for spec in request["tools"]] == ["read"]

        started = events[0].payload
        assert started["request"]["tools"] == ["read"]
        assert started["request"]["system_prompt"] == system.content

    asyncio.run(scenario())


def test_profile_skill_paths_resolve_against_the_skills_root(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        skill_path = write_skill(
            tmp_path / "coding" / "code-review",
            name="code-review",
            description="Review a diff.",
            body="# Code review\n\nFind blockers.",
        )
        loop, llm, _, _ = build(
            [assistant(TextContent(text="ok"))], skills_root=tmp_path
        )

        await loop.run(
            session_id="s1",
            user_input="review this",
            profile=make_profile(tools=(), skills=["coding/code-review"]),
        )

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
        loop, llm, _, _ = build(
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
        )

        result = await loop.run(
            session_id="s1",
            user_input="extract the pdf",
            profile=make_profile(tools=(), skills=["pdf-tools"]),
        )

        assert result.stop_reason == "completed"
        second_request = llm.requests[1]["messages"]
        tool_result = next(
            message
            for message in second_request
            if isinstance(message, ToolResultMessage)
        )
        assert "# PDF tools" in tool_result.content
        assert "Read the reference first." in tool_result.content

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
        loop, llm, store, events = build(
            [assistant(TextContent(text="ok"))], skills_root=tmp_path
        )

        await loop.run(
            session_id="s1",
            user_input="do the thing",
            profile=make_profile(tools=(), skills=["hidden"]),
            skill="hidden",
        )

        system = llm.requests[0]["messages"][0]
        assert isinstance(system, SystemMessage)
        assert "<available_skills>" not in system.content
        assert llm.requests[0]["tools"] == []

        user = llm.requests[0]["messages"][1]
        assert isinstance(user, UserMessage)
        assert user.content.startswith('<skill name="hidden"')
        assert "# Hidden\n\nPrivate instructions." in user.content
        assert user.content.endswith("do the thing")

        path = await store.path("s1")
        assert isinstance(path[0].message, UserMessage)
        assert path[0].message.content == user.content
        assert events[0].payload["input"] == user.content

    asyncio.run(scenario())


def test_an_unknown_explicit_skill_is_refused(tmp_path: Path) -> None:
    async def scenario() -> None:
        write_skill(tmp_path / "known", name="known", description="Known.")
        loop, llm, _, _ = build(
            [assistant(TextContent(text="never"))], skills_root=tmp_path
        )

        with pytest.raises(UnknownSkill, match="unknown skill 'missing'"):
            await loop.run(
                session_id="s1",
                user_input="hi",
                profile=make_profile(tools=(), skills=["known"]),
                skill="missing",
            )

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
        loop, llm, store, _ = build(
            [assistant(TextContent(text="ok"))], skills_root=tmp_path
        )
        conversation = Conversation(loop=loop, store=store)

        await conversation.say(
            session_id="s1",
            text="go",
            profile=make_profile(tools=(), skills=["known"]),
            skill="known",
        )

        user = llm.requests[0]["messages"][1]
        assert isinstance(user, UserMessage)
        assert '<skill name="known"' in user.content
        assert user.content.endswith("go")

    asyncio.run(scenario())


@pytest.mark.parametrize("path", ["/tmp/skill", "../skill", "~/skill", "@skill"])
def test_profile_skill_paths_must_be_relative(path: str) -> None:
    with pytest.raises(ValidationError, match="relative to SKILLS_DIR"):
        make_profile(tools=(), skills=[path])


def test_skills_without_a_root_are_refused(tmp_path: Path) -> None:
    async def scenario() -> None:
        write_skill(tmp_path / "known", name="known", description="Known.")
        loop, llm, _, _ = build([assistant(TextContent(text="never"))])

        with pytest.raises(ValueError, match="SKILLS_DIR"):
            await loop.run(
                session_id="s1",
                user_input="hi",
                profile=make_profile(tools=(), skills=["known"]),
            )

        assert llm.requests == []

    asyncio.run(scenario())


def test_a_profile_without_skills_keeps_the_plain_prompt() -> None:
    async def scenario() -> None:
        loop, llm, _, _ = build([assistant(TextContent(text="ok"))])

        await loop.run(
            session_id="s1",
            user_input="hi",
            profile=make_profile(tools=()),
        )

        system = llm.requests[0]["messages"][0]
        assert isinstance(system, SystemMessage)
        assert system.content == "You are a test agent."
        assert llm.requests[0]["tools"] == []

    asyncio.run(scenario())
