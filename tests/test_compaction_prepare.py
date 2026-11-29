"""Compaction planning: where the cut lands and what it carries forward."""

from __future__ import annotations

import asyncio

from app.agent.compaction import prepare
from app.core.messages import CompactionSummaryMessage
from tests.fakes import InMemorySessionStore, compaction_row
from tests.helpers import SUMMARY, seed


def test_the_cut_keeps_the_newest_turns_that_fit() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=5)
        path = await store.path("s1")

        preparation = prepare(path, keep_recent_tokens=250)

        assert preparation is not None
        assert preparation.first_kept_entry_id == path[6].id
        assert [message.role for message in preparation.messages] == [
            "user",
            "assistant",
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert preparation.previous_summary is None
        assert preparation.tokens_before == 515

    asyncio.run(scenario())


def test_a_session_that_fits_has_nothing_to_compact() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=2)
        path = await store.path("s1")

        assert prepare(path, keep_recent_tokens=20_000) is None

    asyncio.run(scenario())


def test_a_second_compaction_starts_after_the_previous_summary() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=5)
        first = prepare(await store.path("s1"), keep_recent_tokens=250)
        assert first is not None
        await store.append(
            "s1",
            [
                compaction_row(
                    CompactionSummaryMessage(
                        summary=SUMMARY,
                        tokens_before=first.tokens_before,
                        first_kept_entry_id=first.first_kept_entry_id,
                    ),
                    entry_id="c1",
                )
            ],
        )

        second = prepare(await store.path("s1"), keep_recent_tokens=1)

        assert second is not None
        assert second.previous_summary == SUMMARY
        assert [message.role for message in second.messages] == [
            "user",
            "assistant",
        ]
        assert second.first_kept_entry_id != first.first_kept_entry_id

    asyncio.run(scenario())
