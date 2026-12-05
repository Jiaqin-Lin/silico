"""Going back to an answer: the caller decides whether to summarize the branch."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.agent.compaction import BRANCH_SUMMARY_PREAMBLE, NothingToSummarize
from app.core.messages import (
    AssistantMessage,
    BranchSummaryMessage,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
    content_text,
)
from app.core.tools import ToolRegistry
from app.store import BranchSummaryEntry, FileSessionStore, SessionRecord
from tests.fakes import (
    FakeLLM,
    assistant,
    declared_registry,
    entries,
    file_store,
    make_config,
    make_registry,
    session_for,
)


async def open_session(
    tmp_path: Path,
    replies: list[AssistantMessage],
    tools: ToolRegistry | None = None,
    config=None,
) -> tuple[object, FakeLLM, FileSessionStore, SessionRecord]:
    """A session over a temporary file store; the caller seeds it if it wants."""
    store = file_store(tmp_path / "sessions")
    record = await store.create(agent="test", cwd=str(tmp_path))
    llm = FakeLLM(replies)
    session = session_for(
        store,
        record,
        llm,
        tools=tools or make_registry([]),
        config=config,
    )
    return session, llm, store, record


async def seed_branch(store: FileSessionStore, record: SessionRecord) -> str:
    """An answer, then a follow-up in which tools read and change files."""
    await store.append(
        record.id,
        entries(UserMessage(content=[TextContent(text="the question")]), ids=["u0"]),
    )
    await store.append(
        record.id,
        entries(assistant(TextContent(text="the first answer")), ids=["a0"]),
    )
    await store.append(
        record.id,
        entries(UserMessage(content=[TextContent(text="read it")]), ids=["u1"]),
    )
    await store.append(
        record.id,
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
        record.id,
        entries(
            ToolResultMessage(
                tool_call_id="c1", tool_name="look", content=[TextContent(text="seen")]
            ),
            ToolResultMessage(
                tool_call_id="c2",
                tool_name="change",
                content=[TextContent(text="changed")],
            ),
            ToolResultMessage(
                tool_call_id="c3", tool_name="read", content=[TextContent(text="read")]
            ),
            ids=["t1", "t2", "t3"],
        ),
    )
    await store.append(
        record.id, entries(assistant(TextContent(text="all done")), ids=["a2"])
    )
    return "a0"


def test_tree_without_a_summary_makes_no_extra_model_call(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        llm = FakeLLM(
            [
                assistant(TextContent(text="the first answer")),
                assistant(TextContent(text="the follow-up answer")),
                assistant(TextContent(text="the new answer")),
            ]
        )
        loop = session_for(
            store,
            record,
            llm,
            tools=make_registry([]),
            config=make_config(tools=()),
        )

        await loop.say("the question")
        target = (await store.path(record.id))[-1].id
        await loop.say("a follow-up")

        result = await loop.tree(
            from_entry_id=target,
            text="another question",
        )

        assert len(llm.requests) == 3
        assert result.summary_entry_id is None
        assert result.summary_error is None
        assert not any(
            isinstance(entry, BranchSummaryEntry)
            for entry in await store.path(record.id)
        )

    asyncio.run(scenario())


def test_switching_a_branch_moves_the_leaf_without_a_model_call(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        loop, llm, store, record = await open_session(
            tmp_path,
            [],
            declared_registry(),
            config=make_config(tools=("look", "change")),
        )
        target = await seed_branch(store, record)

        result = await loop.switch_branch(from_entry_id=target)

        assert result.summary_entry_id is None
        assert result.summary_error is None
        assert len(llm.requests) == 0
        assert await store.leaf(record.id) == target
        assert [entry.id for entry in await store.path(record.id)] == ["u0", "a0"]

    asyncio.run(scenario())


def test_switching_a_branch_can_store_the_summary_without_answering(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        loop, llm, store, record = await open_session(
            tmp_path,
            [assistant(TextContent(text="the branch summary"))],
            declared_registry(),
            config=make_config(tools=("look", "change")),
        )
        target = await seed_branch(store, record)

        result = await loop.switch_branch(from_entry_id=target, summarize=True)

        assert result.summary_error is None
        assert result.summary_entry_id is not None
        assert len(llm.requests) == 1
        path = await store.path(record.id)
        assert [entry.type for entry in path] == [
            "message",
            "message",
            "branch_summary",
        ]
        summary = path[2]
        assert summary.id == result.summary_entry_id
        assert summary.parent_id == target
        assert isinstance(summary, BranchSummaryEntry)
        assert await store.leaf(record.id) == result.summary_entry_id

    asyncio.run(scenario())


def test_treeing_at_the_leaf_with_summarize_is_a_caller_mistake(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        loop, llm, store, record = await open_session(
            tmp_path,
            [assistant(TextContent(text="the first answer"))],
            config=make_config(tools=()),
        )

        await loop.say("the question")
        leaf = await store.leaf(record.id)

        # At the head there is no branch to leave, so the flag asked for a
        # summary that cannot exist. That is a mistake, not a tree variant:
        # report it before the leaf moves or a request is spent.
        with pytest.raises(NothingToSummarize, match="nothing to summarize"):
            await loop.tree(
                from_entry_id=leaf,
                text="same place",
                summarize=True,
            )

        assert len(llm.requests) == 1
        assert await store.leaf(record.id) == leaf
        assert (
            len(
                [
                    entry
                    for entry in await store.path(record.id)
                    if entry.type == "message"
                ]
            )
            == 2
        )

    asyncio.run(scenario())


def test_treeing_at_the_leaf_without_summarize_just_continues(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        loop, _, store, record = await open_session(
            tmp_path,
            [
                assistant(TextContent(text="the first answer")),
                assistant(TextContent(text="the new answer")),
            ],
            config=make_config(tools=()),
        )

        await loop.say("the question")
        leaf = await store.leaf(record.id)

        result = await loop.tree(
            from_entry_id=leaf,
            text="same place",
        )

        assert result.run.output == "the new answer"
        assert result.summary_entry_id is None
        assert result.summary_error is None
        assert [
            entry.message.role
            for entry in await store.path(record.id)
            if entry.type == "message"
        ] == ["user", "assistant", "user", "assistant"]

    asyncio.run(scenario())


def test_the_summary_lands_under_the_target_and_before_the_new_question(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        loop, llm, store, record = await open_session(
            tmp_path,
            [
                assistant(TextContent(text="the branch summary")),
                assistant(TextContent(text="the new answer")),
            ],
            declared_registry(),
            config=make_config(tools=("look", "change")),
        )
        target = await seed_branch(store, record)

        result = await loop.tree(
            from_entry_id=target,
            text="go back",
            summarize=True,
        )

        assert result.run.output == "the new answer"
        assert result.summary_error is None
        assert result.summary_entry_id is not None

        path = await store.path(record.id)
        assert [entry.type for entry in path] == [
            "message",
            "message",
            "branch_summary",
            "message",
            "message",
        ]
        summary = path[2]
        assert summary.id == result.summary_entry_id
        assert summary.parent_id == target
        assert isinstance(summary, BranchSummaryEntry)
        assert summary.from_id == "a2"
        assert summary.summary.startswith(BRANCH_SUMMARY_PREAMBLE)
        assert "the branch summary" in summary.summary

        # The summary request reads the abandoned branch, not the new question.
        prompt = content_text(llm.requests[0]["messages"][1].content)
        assert "<conversation>" in prompt
        assert "[User]: read it" in prompt
        assert '[Assistant tool calls]: look(path="a.txt")' in prompt
        assert "[Tool result]" not in prompt
        assert "Additional focus" not in prompt

        # The run that follows reads the summary as a user message.
        sent = llm.requests[1]["messages"]
        assert any(
            getattr(message, "role", None) == "user"
            and "came back from" in content_text(message.content)
            and "the branch summary" in content_text(message.content)
            for message in sent
        )

    asyncio.run(scenario())


def test_a_failed_summary_does_not_block_the_tree(tmp_path: Path) -> None:
    async def scenario() -> None:
        loop, _, store, record = await open_session(
            tmp_path,
            [
                assistant(stop_reason="length"),
                assistant(TextContent(text="still answered")),
            ],
            declared_registry(),
            config=make_config(tools=("look", "change")),
        )
        target = await seed_branch(store, record)

        result = await loop.tree(
            from_entry_id=target,
            text="go back",
            summarize=True,
        )

        assert result.run.output == "still answered"
        assert result.summary_entry_id is None
        assert result.summary_error == "branch summarization hit the output token limit"
        assert [
            entry.message.role
            for entry in await store.path(record.id)
            if entry.type == "message"
        ] == ["user", "assistant", "user", "assistant"]

    asyncio.run(scenario())


def test_branch_files_come_from_the_declaration_not_the_tool_name(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        loop, _, store, record = await open_session(
            tmp_path,
            [
                assistant(TextContent(text="Done.")),
                assistant(TextContent(text="the new answer")),
            ],
            declared_registry(),
            config=make_config(tools=("look", "change")),
        )
        target = await seed_branch(store, record)

        result = await loop.tree(
            from_entry_id=target,
            text="go back",
            summarize=True,
        )

        summary = next(
            entry.to_message()
            for entry in await store.path(record.id)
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
