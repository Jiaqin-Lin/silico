"""Projection: turning a stored path into the messages the model sees."""

from __future__ import annotations

import asyncio

from app.core.messages import CompactionSummaryMessage, UserMessage
from app.store import project, project_entries
from tests.fakes import InMemorySessionStore
from tests.helpers import SUMMARY, seed


async def summarize(store: InMemorySessionStore, summary: str, kept: str) -> str:
    entries = await store.append(
        "s1",
        [
            CompactionSummaryMessage(
                summary=summary, tokens_before=10, first_kept_entry_id=kept
            )
        ],
    )
    return entries[0].id


def test_projection_replaces_the_summarized_part() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=2)
        path = await store.path("s1")
        await summarize(store, SUMMARY, path[2].id)

        messages = project(await store.path("s1"))

        assert [message.role for message in messages] == [
            "compactionSummary",
            "user",
            "assistant",
        ]
        assert messages[0].summary == SUMMARY

    asyncio.run(scenario())


def test_without_a_summary_the_path_is_unchanged() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=2)
        path = await store.path("s1")

        assert project_entries(path) == path

    asyncio.run(scenario())


def test_a_newer_summary_replaces_the_older_one() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=2)
        path = await store.path("s1")
        await summarize(store, "the first summary", path[2].id)
        # A compaction only ever summarizes up to the newest summary, so the
        # second cut lands after it, never before.
        kept = (await store.append("s1", [UserMessage(content="the next question")]))[
            0
        ].id
        second = await summarize(store, "the second summary", kept)

        projected = project_entries(await store.path("s1"))

        assert [entry.id for entry in projected] == [second, kept]

    asyncio.run(scenario())


def test_a_summary_pointing_at_a_missing_entry_keeps_only_what_follows() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        await seed(store, turns=2)
        summary = await summarize(store, SUMMARY, "gone")

        projected = project_entries(await store.path("s1"))

        assert [entry.id for entry in projected] == [summary]

    asyncio.run(scenario())
