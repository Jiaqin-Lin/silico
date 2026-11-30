"""The branch a tree walk leaves behind: path arithmetic and what its summary sees."""

from __future__ import annotations

import asyncio
from pathlib import Path

from app.agent.compaction import (
    BranchPreparation,
    collect_branch_entries,
    summarize_branch,
)
from app.core.messages import SystemMessage, TextContent, UserMessage, content_text
from tests.fakes import FakeLLM, assistant, entries, file_store
from tests.helpers import SUMMARY, seed


def test_a_system_message_does_not_take_the_branch_token_budget() -> None:
    async def scenario() -> None:
        branch = BranchPreparation(
            entries=[
                *entries(UserMessage(content=[TextContent(text="old question")])),
                *entries(assistant(TextContent(text="old answer"))),
                *entries(SystemMessage(content="x" * 1000)),
                *entries(UserMessage(content=[TextContent(text="new question")])),
                *entries(assistant(TextContent(text="new answer"))),
            ],
            common_ancestor_id=None,
        )
        llm = FakeLLM([assistant(TextContent(text=SUMMARY))])

        await summarize_branch(llm, branch, token_budget=250)

        prompt = content_text(llm.requests[0]["messages"][1].content)
        assert "old question" in prompt
        assert "new question" in prompt
        assert "x" * 1000 not in prompt

    asyncio.run(scenario())


def test_the_branch_is_everything_the_new_path_does_not_share(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        session_id = await seed(store, turns=3)
        path = await store.path(session_id)

        branch = collect_branch_entries(path, path[:4])

        assert branch.common_ancestor_id == path[3].id
        assert [entry.id for entry in branch.entries] == [path[4].id, path[5].id]
        await store.close()

    asyncio.run(scenario())


def test_a_branch_point_at_the_leaf_has_nothing_to_summarize(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        session_id = await seed(store, turns=2)
        path = await store.path(session_id)

        branch = collect_branch_entries(path, path)

        assert branch.entries == []
        assert branch.common_ancestor_id == path[-1].id
        await store.close()

    asyncio.run(scenario())


def test_a_branch_point_after_the_first_turn_shares_only_the_question(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="tester", cwd="/work")
        first = await store.append(
            record.id, entries(UserMessage(content=[TextContent(text="the question")]))
        )
        second = await store.append(record.id, entries(assistant()))

        branch = collect_branch_entries(await store.path(record.id), first)

        assert branch.common_ancestor_id == first[0].id
        assert [entry.id for entry in branch.entries] == [second[0].id]
        await store.close()

    asyncio.run(scenario())
