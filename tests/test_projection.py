"""Projection: turning a stored path into the messages the model sees."""

from __future__ import annotations

import asyncio
from pathlib import Path

from app.core.messages import CompactionSummaryMessage, TextContent, UserMessage
from app.store import ContextEditEntry, FileSessionStore, project, project_entries
from tests.fakes import compaction_row, entries, file_store, sequence_timestamp
from tests.helpers import SUMMARY, seed


async def summarize(
    store: FileSessionStore, session_id: str, summary: str, kept: str
) -> str:
    entry = compaction_row(
        CompactionSummaryMessage(
            summary=summary, tokens_before=10, first_kept_entry_id=kept
        ),
        entry_id=f"summary-{kept}",
    )
    await store.append(session_id, [entry])
    return entry.id


def test_projection_replaces_the_summarized_part(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        session_id = await seed(store, turns=2)
        path = await store.path(session_id)
        await summarize(store, session_id, SUMMARY, path[2].id)

        messages = project(await store.path(session_id))

        assert [message.role for message in messages] == [
            "compactionSummary",
            "user",
            "assistant",
        ]
        assert messages[0].summary == SUMMARY
        await store.close()

    asyncio.run(scenario())


def test_without_a_summary_the_path_is_unchanged(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        session_id = await seed(store, turns=2)
        path = await store.path(session_id)

        assert project_entries(path) == path
        await store.close()

    asyncio.run(scenario())


def test_a_newer_summary_replaces_the_older_one(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        session_id = await seed(store, turns=2)
        path = await store.path(session_id)
        await summarize(store, session_id, "the first summary", path[2].id)
        kept = (
            await store.append(
                session_id, entries(UserMessage(content=[TextContent(text="next")]))
            )
        )[0].id
        second = await summarize(store, session_id, "the second summary", kept)

        projected = project_entries(await store.path(session_id))

        assert [entry.id for entry in projected] == [second, kept]
        await store.close()

    asyncio.run(scenario())


def test_a_summary_pointing_at_a_missing_entry_keeps_only_what_follows(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        session_id = await seed(store, turns=2)
        summary = await summarize(store, session_id, SUMMARY, "gone")

        projected = project_entries(await store.path(session_id))

        assert [entry.id for entry in projected] == [summary]
        await store.close()

    asyncio.run(scenario())


def test_a_context_edit_hides_its_target(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        session_id = await seed(store, turns=2)
        path = await store.path(session_id)
        await store.append(
            session_id,
            [
                ContextEditEntry(
                    id="edit",
                    parent_id=None,
                    timestamp=sequence_timestamp(),
                    target_id=path[1].id,
                )
            ],
        )

        projected = project_entries(await store.path(session_id))

        assert [entry.id for entry in projected] == [
            path[0].id,
            path[2].id,
            path[3].id,
            "edit",
        ]
        assert [message.role for message in project(await store.path(session_id))] == [
            "user",
            "user",
            "assistant",
        ]
        await store.close()

    asyncio.run(scenario())
