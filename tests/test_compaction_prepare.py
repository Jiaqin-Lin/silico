"""Compaction planning: where the cut lands and what it carries forward."""

from __future__ import annotations

import asyncio
from pathlib import Path

from app.agent.compaction import prepare
from app.core.messages import CompactionSummaryMessage, SystemMessage
from tests.fakes import compaction_row, entries, file_store
from tests.helpers import SUMMARY, seed


def test_the_cut_keeps_the_newest_turns_that_fit(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        session_id = await seed(store, turns=5)
        path = await store.path(session_id)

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
        await store.close()

    asyncio.run(scenario())


def test_system_messages_are_prompt_state_not_conversation(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="test", cwd=str(tmp_path))
        await store.append(record.id, entries(SystemMessage(content="x" * 100)))
        await seed(store, record.id, turns=2)
        path = await store.path(record.id)

        preparation = prepare(path, keep_recent_tokens=1)

        assert preparation is not None
        assert [message.role for message in preparation.messages] == [
            "user",
            "assistant",
        ]
        assert preparation.tokens_before == 206
        await store.close()

    asyncio.run(scenario())


def test_a_session_that_fits_has_nothing_to_compact(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        session_id = await seed(store, turns=2)
        path = await store.path(session_id)

        assert prepare(path, keep_recent_tokens=20_000) is None
        await store.close()

    asyncio.run(scenario())


def test_a_second_compaction_starts_after_the_previous_summary(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        session_id = await seed(store, turns=5)
        first = prepare(await store.path(session_id), keep_recent_tokens=250)
        assert first is not None
        await store.append(
            session_id,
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

        second = prepare(await store.path(session_id), keep_recent_tokens=1)

        assert second is not None
        assert second.previous_summary == SUMMARY
        assert [message.role for message in second.messages] == [
            "user",
            "assistant",
        ]
        assert second.first_kept_entry_id != first.first_kept_entry_id
        await store.close()

    asyncio.run(scenario())
