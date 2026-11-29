"""The branch a tree walk leaves behind: path arithmetic, no model calls."""

from __future__ import annotations

import asyncio
from pathlib import Path

from app.agent.compaction import collect_branch_entries
from app.core.messages import UserMessage
from tests.fakes import assistant, entries, file_store
from tests.helpers import seed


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
            record.id, entries(UserMessage(content="the question"))
        )
        second = await store.append(record.id, entries(assistant()))

        branch = collect_branch_entries(await store.path(record.id), first)

        assert branch.common_ancestor_id == first[0].id
        assert [entry.id for entry in branch.entries] == [second[0].id]
        await store.close()

    asyncio.run(scenario())
