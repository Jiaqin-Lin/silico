"""Forking with a summary: the caller decides, and a failure still navigates."""

from __future__ import annotations

import asyncio

import pytest

from app.agent.compaction import BRANCH_SUMMARY_PREAMBLE, NothingToSummarize
from app.core.messages import (
    AssistantMessage,
    BranchSummaryMessage,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
)
from app.core.tools import ToolRegistry
from app.store import BranchSummaryEntry
from tests.fakes import (
    FakeLLM,
    InMemorySessionStore,
    assistant,
    declared_registry,
    entries,
    make_bus,
    make_config,
    make_registry,
    session_over,
)


def make_session(
    store: InMemorySessionStore,
    replies: list[AssistantMessage],
    tools: ToolRegistry | None = None,
):
    llm = FakeLLM(replies)
    return (
        session_over(
            store,
            stream_fn=llm,
            tools=tools or make_registry([]),
            events=make_bus([]),
        ),
        llm,
    )


async def seed_branch(store: InMemorySessionStore) -> str:
    """An answer, then a follow-up in which tools read and change files."""
    await store.ensure("s1", agent="tester")
    await store.append("s1", entries(UserMessage(content="the question"), ids=["u0"]))
    await store.append(
        "s1", entries(assistant(TextContent(text="the first answer")), ids=["a0"])
    )
    await store.append("s1", entries(UserMessage(content="read it"), ids=["u1"]))
    await store.append(
        "s1",
        entries(
            assistant(
                TextContent(text="looking"),
                ToolCallContent(id="c1", name="look", arguments={"path": "a.txt"}),
                ToolCallContent(id="c2", name="change", arguments={"path": "b.txt"}),
                # A tool whose name is familiar but that declares nothing.
                ToolCallContent(id="c3", name="read", arguments={"path": "c.txt"}),
                stop_reason="tool_use",
            ),
            ids=["a1"],
        ),
    )
    await store.append(
        "s1",
        entries(
            ToolResultMessage(tool_call_id="c1", tool_name="look", content="seen"),
            ToolResultMessage(tool_call_id="c2", tool_name="change", content="changed"),
            ToolResultMessage(tool_call_id="c3", tool_name="read", content="read"),
            ids=["t1", "t2", "t3"],
        ),
    )
    await store.append(
        "s1", entries(assistant(TextContent(text="all done")), ids=["a2"])
    )
    return "a0"


def test_fork_without_a_summary_makes_no_extra_model_call() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        loop, llm = make_session(
            store,
            [
                assistant(TextContent(text="the first answer")),
                assistant(TextContent(text="the follow-up answer")),
                assistant(TextContent(text="the new answer")),
            ],
        )
        config = make_config(tools=())

        await loop.say(session_id="s1", text="the question", config=config)
        target = (await store.path("s1"))[-1].id
        await loop.say(session_id="s1", text="a follow-up", config=config)

        result = await loop.fork(
            session_id="s1",
            from_entry_id=target,
            text="another question",
            config=config,
        )

        assert len(llm.requests) == 3
        assert result.summary_entry_id is None
        assert result.summary_error is None
        assert not any(
            entry.kind == "branchSummary" for entry in await store.path("s1")
        )

    asyncio.run(scenario())


def test_forking_at_the_leaf_with_summarize_is_a_caller_mistake() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        loop, llm = make_session(
            store, [assistant(TextContent(text="the first answer"))]
        )
        config = make_config(tools=())

        await loop.say(session_id="s1", text="the question", config=config)
        leaf = (await store.path("s1"))[-1].id

        # At the head there is no branch to leave, so the flag asked for a summary
        # that cannot exist. That is a mistake, not a fork variant: report it
        # before the cursor moves or a request is spent.
        with pytest.raises(NothingToSummarize, match="nothing to summarize"):
            await loop.fork(
                session_id="s1",
                from_entry_id=leaf,
                text="same place",
                config=config,
                summarize=True,
            )

        assert len(llm.requests) == 1
        assert (await store.get("s1")).current_entry_id == leaf
        assert [entry.kind for entry in await store.path("s1")] == [
            "user",
            "assistant",
        ]

    asyncio.run(scenario())


def test_forking_at_the_leaf_without_summarize_just_continues() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        loop, _ = make_session(
            store,
            [
                assistant(TextContent(text="the first answer")),
                assistant(TextContent(text="the new answer")),
            ],
        )
        config = make_config(tools=())

        await loop.say(session_id="s1", text="the question", config=config)
        leaf = (await store.path("s1"))[-1].id

        result = await loop.fork(
            session_id="s1",
            from_entry_id=leaf,
            text="same place",
            config=config,
        )

        assert result.run.output == "the new answer"
        assert result.summary_entry_id is None
        assert result.summary_error is None
        assert [entry.kind for entry in await store.path("s1")] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]

    asyncio.run(scenario())


def test_the_summary_lands_under_the_fork_point_and_before_the_new_question() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        loop, llm = make_session(
            store,
            [
                assistant(TextContent(text="the branch summary")),
                assistant(TextContent(text="the new answer")),
            ],
            declared_registry(),
        )
        config = make_config(tools=("look", "change"))
        target = await seed_branch(store)

        result = await loop.fork(
            session_id="s1",
            from_entry_id=target,
            text="go back",
            config=config,
            summarize=True,
        )

        assert result.run.output == "the new answer"
        assert result.summary_error is None
        assert result.summary_entry_id is not None

        path = await store.path("s1")
        assert [entry.kind for entry in path] == [
            "user",
            "assistant",
            "branchSummary",
            "user",
            "assistant",
        ]
        summary = path[2]
        assert summary.id == result.summary_entry_id
        assert summary.parent_id == target
        assert isinstance(summary, BranchSummaryEntry)
        assert summary.from_id == "a2"
        assert summary.summary.startswith(BRANCH_SUMMARY_PREAMBLE)
        assert "the branch summary" in summary.summary

        # The summary request reads the abandoned branch, not the new question.
        prompt = llm.requests[0]["messages"][1].content
        assert "<conversation>" in prompt
        assert "[User]: read it" in prompt
        assert '[Assistant tool calls]: look(path="a.txt")' in prompt
        assert "[Tool result]" not in prompt
        assert "Additional focus" not in prompt

        # The run that follows reads the summary as a user message.
        sent = llm.requests[1]["messages"]
        assert any(
            getattr(message, "role", None) == "user"
            and "came back from" in message.content
            and "the branch summary" in message.content
            for message in sent
        )

    asyncio.run(scenario())


def test_a_failed_summary_does_not_block_the_fork() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        loop, llm = make_session(
            store,
            [
                assistant(stop_reason="length"),
                assistant(TextContent(text="still answered")),
            ],
            declared_registry(),
        )
        config = make_config(tools=("look", "change"))
        target = await seed_branch(store)

        result = await loop.fork(
            session_id="s1",
            from_entry_id=target,
            text="go back",
            config=config,
            summarize=True,
        )

        assert result.run.output == "still answered"
        assert result.summary_entry_id is None
        assert result.summary_error == "branch summarization hit the output token limit"
        assert [entry.kind for entry in await store.path("s1")] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]

    asyncio.run(scenario())


def test_branch_files_come_from_the_declaration_not_the_tool_name() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        loop, llm = make_session(
            store,
            [
                assistant(TextContent(text="Done.")),
                assistant(TextContent(text="the new answer")),
            ],
            declared_registry(),
        )
        config = make_config(tools=("look", "change"))
        target = await seed_branch(store)

        result = await loop.fork(
            session_id="s1",
            from_entry_id=target,
            text="go back",
            config=config,
            summarize=True,
        )

        summary = next(
            entry.to_message()
            for entry in await store.path("s1")
            if isinstance(entry, BranchSummaryEntry)
        )
        assert isinstance(summary, BranchSummaryMessage)
        assert summary.read_files == ["a.txt"]
        assert summary.modified_files == ["b.txt"]
        assert "<read-files>\na.txt\n</read-files>" in summary.summary
        assert "<modified-files>\nb.txt\n</modified-files>" in summary.summary
        assert "c.txt" not in summary.summary
        assert result.summary_entry_id is not None

    asyncio.run(scenario())
