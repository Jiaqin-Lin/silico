"""The branch a fork leaves behind: path arithmetic, no model calls."""

from __future__ import annotations

import asyncio

from app.agent.compaction import collect_branch_entries
from app.core.messages import UserMessage
from tests.fakes import InMemorySessionStore, assistant, entries
from tests.helpers import seed


def test_the_branch_is_everything_the_new_path_does_not_share() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=3)
        path = await store.path("s1")

        branch = collect_branch_entries(path, path[:4])

        assert branch.common_ancestor_id == path[3].id
        assert [entry.id for entry in branch.entries] == [path[4].id, path[5].id]

    asyncio.run(scenario())


def test_a_fork_at_the_leaf_has_nothing_to_summarize() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=2)
        path = await store.path("s1")

        branch = collect_branch_entries(path, path)

        assert branch.entries == []
        assert branch.common_ancestor_id == path[-1].id

    asyncio.run(scenario())


def test_a_fork_from_the_first_turn_shares_only_the_question() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await store.ensure("s1", agent="tester")
        first = await store.append("s1", entries(UserMessage(content="the question")))
        await store.append("s1", entries(assistant()))

        branch = collect_branch_entries(await store.path("s1"), first)

        assert branch.common_ancestor_id == first[0].id
        assert [entry.id for entry in branch.entries] == [
            (await store.path("s1"))[1].id
        ]

    asyncio.run(scenario())
