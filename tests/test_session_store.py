"""The session store contract, checked against the file store.

The file format itself is `test_session_file.py`'s subject. Here the tests say
what any caller may rely on: a record, a chain from the leaf, one leaf per
session, and errors for ids that do not belong.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.core.messages import (
    CompactionSummaryMessage,
    TextContent,
    ToolResultMessage,
    UserMessage,
)
from app.store import (
    CompactionEntry,
    EntryConflict,
    MessageEntry,
    SessionInfoEntry,
    SessionReader,
    UnknownEntry,
    UnknownSession,
)
from tests.fakes import (
    FixedClock,
    assistant,
    compaction_row,
    entries,
    file_store,
    sequence_timestamp,
)

CWD = "/Users/reuben/科研"


def test_a_reader_cannot_change_a_transcript() -> None:
    reads = {"find", "path", "leaf", "get_entry", "list"}
    writes = {"create", "append", "set_leaf", "delete", "close"}

    assert reads <= set(dir(SessionReader))
    assert writes & set(dir(SessionReader)) == set()


def test_create_gives_a_record_before_any_entry_exists(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="tester", cwd=CWD)

        assert record.agent == "tester"
        assert record.cwd == CWD
        assert record.name is None
        assert await store.path(record.id) == []
        assert await store.leaf(record.id) is None
        assert await store.find(cwd=CWD, session_id=record.id) is None
        await store.close()

    asyncio.run(scenario())


def test_append_chains_entries_and_advances_the_leaf(tmp_path: Path) -> None:
    moment = FixedClock().now()

    async def scenario() -> None:
        store = file_store(tmp_path / "sessions", clock=FixedClock())
        record = await store.create(agent="tester", cwd=CWD)

        first = await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="hi")]), ids=["u1"]),
        )
        assert [(entry.id, entry.parent_id) for entry in first] == [("u1", None)]
        assert first[0].timestamp == moment
        assert await store.leaf(record.id) == "u1"

        second = await store.append(
            record.id, entries(assistant(TextContent(text="hello")), ids=["a1"])
        )
        assert second[0].parent_id == "u1"
        assert await store.leaf(record.id) == "a1"

        # Several entries in one call are chained in the order given.
        both = await store.append(
            record.id,
            entries(
                UserMessage(content=[TextContent(text="one")]),
                UserMessage(content=[TextContent(text="two")]),
                ids=["u2", "u3"],
            ),
        )
        assert [(entry.id, entry.parent_id) for entry in both] == [
            ("u2", "a1"),
            ("u3", "u2"),
        ]
        assert await store.leaf(record.id) == "u3"
        assert [entry.id for entry in await store.path(record.id)] == [
            "u1",
            "a1",
            "u2",
            "u3",
        ]
        await store.close()

    asyncio.run(scenario())


def test_path_can_stop_at_an_older_entry(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="tester", cwd=CWD)
        await store.append(
            record.id, entries(UserMessage(content=[TextContent(text="q")]), ids=["u1"])
        )
        await store.append(
            record.id, entries(assistant(TextContent(text="a")), ids=["a1"])
        )
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="next")]), ids=["u2"]),
        )

        assert [entry.id for entry in await store.path(record.id, up_to="a1")] == [
            "u1",
            "a1",
        ]
        await store.close()

    asyncio.run(scenario())


def test_set_leaf_leaves_the_other_branch_readable(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="tester", cwd=CWD)
        await store.append(
            record.id, entries(UserMessage(content=[TextContent(text="q")]), ids=["u1"])
        )
        await store.append(
            record.id, entries(assistant(TextContent(text="first")), ids=["a1"])
        )

        await store.set_leaf(record.id, "u1")
        await store.append(
            record.id, entries(assistant(TextContent(text="second")), ids=["a2"])
        )

        assert [entry.id for entry in await store.path(record.id)] == ["u1", "a2"]
        assert [entry.id for entry in await store.path(record.id, up_to="a1")] == [
            "u1",
            "a1",
        ]
        assert (await store.get_entry(record.id, "a1")).parent_id == "u1"
        await store.close()

    asyncio.run(scenario())


def test_find_returns_the_session_in_its_workspace(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="tester", cwd=CWD)
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="hi")]), ids=["u1"]),
        )
        await store.close()

        reopened = file_store(tmp_path / "sessions")
        found = await reopened.find(cwd=CWD, session_id=record.id)

        assert found is not None
        assert found.id == record.id
        assert found.cwd == CWD
        assert await reopened.find(cwd="/other", session_id=record.id) is None
        await reopened.close()

    asyncio.run(scenario())


def test_list_is_newest_first_and_uses_the_latest_name(tmp_path: Path) -> None:
    async def scenario() -> None:
        clock = FixedClock()
        store = file_store(tmp_path / "sessions", clock=clock)
        older = await store.create(agent="tester", cwd=CWD)
        await store.append(
            older.id,
            entries(UserMessage(content=[TextContent(text="one")]), ids=["o1"]),
        )
        clock.advance(1)
        newer = await store.create(agent="tester", cwd=CWD)
        await store.append(
            newer.id,
            entries(UserMessage(content=[TextContent(text="two")]), ids=["n1"]),
        )
        await store.append(
            newer.id,
            [
                SessionInfoEntry(
                    id="rename",
                    parent_id=None,
                    timestamp=sequence_timestamp(),
                    name="文献综述",
                )
            ],
        )

        records = await store.list(cwd=CWD)

        assert [record.id for record in records] == [newer.id, older.id]
        assert records[0].name == "文献综述"
        assert [record.id for record in await store.list(cwd=CWD, limit=1)] == [
            newer.id
        ]
        assert await store.list(cwd="/other") == []
        with pytest.raises(ValueError):
            await store.list(cwd=CWD, limit=0)
        await store.close()

    asyncio.run(scenario())


def test_list_can_narrow_to_one_agent(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        writer = await store.create(agent="writer", cwd=CWD)
        await store.append(
            writer.id,
            entries(UserMessage(content=[TextContent(text="one")]), ids=["w1"]),
        )
        tester = await store.create(agent="tester", cwd=CWD)
        await store.append(
            tester.id,
            entries(UserMessage(content=[TextContent(text="two")]), ids=["t1"]),
        )

        narrowed = await store.list(cwd=CWD, agent="writer")

        assert [record.id for record in narrowed] == [writer.id]
        assert await store.list(cwd=CWD, agent="retired") == []
        assert {record.id for record in await store.list(cwd=CWD)} == {
            writer.id,
            tester.id,
        }
        await store.close()

    asyncio.run(scenario())


def test_workspaces_lists_directories_that_hold_a_session(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        tester = await store.create(agent="tester", cwd=CWD)
        await store.append(
            tester.id,
            entries(UserMessage(content=[TextContent(text="one")]), ids=["t1"]),
        )
        writer = await store.create(agent="writer", cwd="/Users/reuben/other")
        await store.append(
            writer.id,
            entries(UserMessage(content=[TextContent(text="two")]), ids=["w1"]),
        )
        # A created session has no file until its first append.
        await store.create(agent="tester", cwd="/Users/reuben/empty")

        assert set(await store.workspaces()) == {CWD, "/Users/reuben/other"}
        assert await store.workspaces(agent="tester") == [CWD]
        assert await store.workspaces(agent="retired") == []
        await store.close()

    asyncio.run(scenario())


def test_delete_removes_the_session_and_its_entries(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="tester", cwd=CWD)
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="hi")]), ids=["u1"]),
        )

        await store.delete(cwd=CWD, session_id=record.id)

        assert await store.find(cwd=CWD, session_id=record.id) is None
        with pytest.raises(UnknownSession):
            await store.path(record.id)
        await store.close()

    asyncio.run(scenario())


def test_unknown_ids_are_refused(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        with pytest.raises(UnknownSession):
            await store.append(
                "nope", entries(UserMessage(content=[TextContent(text="hi")]))
            )

        record = await store.create(agent="tester", cwd=CWD)
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="hi")]), ids=["u1"]),
        )

        with pytest.raises(UnknownEntry):
            await store.path(record.id, up_to="missing")
        with pytest.raises(UnknownEntry):
            await store.set_leaf(record.id, "missing")
        with pytest.raises(UnknownEntry):
            await store.get_entry(record.id, "missing")
        with pytest.raises(UnknownSession):
            await store.get_entry("nope", "u1")
        await store.close()

    asyncio.run(scenario())


def test_appending_an_existing_entry_changes_nothing(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="tester", cwd=CWD)
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="hi")]), ids=["u1"]),
        )

        again = await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="hi")]), ids=["u1"]),
        )
        assert again == []
        assert len(await store.path(record.id)) == 1

        with pytest.raises(EntryConflict):
            await store.append(
                record.id,
                entries(UserMessage(content=[TextContent(text="other")]), ids=["u1"]),
            )
        await store.close()

    asyncio.run(scenario())


def test_the_same_compaction_id_with_another_reason_is_a_conflict(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="tester", cwd=CWD)
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="hi")]), ids=["u1"]),
        )
        compaction = CompactionEntry(
            id="c1",
            parent_id=None,
            timestamp=sequence_timestamp(),
            summary="the summary",
            first_kept_entry_id="u1",
            tokens_before=100,
            tokens_after=20,
            reason="manual",
        )
        await store.append(record.id, [compaction])

        assert await store.append(record.id, [compaction]) == []
        with pytest.raises(EntryConflict):
            await store.append(
                record.id,
                [
                    CompactionEntry(
                        id="c1",
                        parent_id=None,
                        timestamp=sequence_timestamp(),
                        summary="the summary",
                        first_kept_entry_id="u1",
                        tokens_before=100,
                        tokens_after=20,
                        reason="threshold",
                    )
                ],
            )
        await store.close()

    asyncio.run(scenario())


def test_a_tool_result_is_an_ordinary_entry(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="tester", cwd=CWD)
        result = ToolResultMessage(
            tool_call_id="c1", tool_name="echo", content=[TextContent(text="echo: hi")]
        )

        await store.append(record.id, entries(result, ids=["t1"]))

        stored = await store.get_entry(record.id, "t1")
        assert isinstance(stored, MessageEntry)
        assert stored.message == result
        await store.close()

    asyncio.run(scenario())


def test_a_summary_keeps_its_boundary_and_its_sources(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="tester", cwd=CWD)
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="hi")]), ids=["u1"]),
        )
        summary = compaction_row(
            CompactionSummaryMessage(
                summary="## Goal\nkeep going",
                tokens_before=42,
                first_kept_entry_id="u1",
            ),
            entry_id="c1",
        )
        await store.append(record.id, [summary])

        stored = await store.get_entry(record.id, "c1")

        assert isinstance(stored, CompactionEntry)
        assert stored.first_kept_entry_id == "u1"
        assert stored.tokens_before == 42
        await store.close()

    asyncio.run(scenario())


def test_an_empty_batch_writes_nothing(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="tester", cwd=CWD)

        assert await store.append(record.id, []) == []
        assert await store.path(record.id) == []
        await store.close()

    asyncio.run(scenario())


def test_duplicate_ids_in_one_batch_are_refused(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="tester", cwd=CWD)

        with pytest.raises(ValueError):
            await store.append(
                record.id,
                entries(
                    UserMessage(content=[TextContent(text="one")]),
                    UserMessage(content=[TextContent(text="two")]),
                    ids=["x", "x"],
                ),
            )
        await store.close()

    asyncio.run(scenario())


def test_concurrent_appends_stay_on_one_chain(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions")
        record = await store.create(agent="tester", cwd=CWD)

        await asyncio.gather(
            *(
                store.append(
                    record.id,
                    entries(
                        UserMessage(content=[TextContent(text=f"message {suffix}")]),
                        ids=[suffix],
                    ),
                )
                for suffix in ("a", "b", "c", "d")
            )
        )

        path = await store.path(record.id)
        assert len(path) == 4
        assert path[0].parent_id is None
        assert all(
            later.parent_id == earlier.id
            for earlier, later in zip(path, path[1:], strict=False)
        )
        await store.close()

    asyncio.run(scenario())


def test_a_record_remembers_the_first_question_on_the_current_path(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store = file_store(tmp_path / "sessions", clock=FixedClock())
        record = await store.create(agent="tester", cwd=CWD)
        assert record.first_user_text is None

        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="first")]), ids=["u1"]),
        )
        await store.append(
            record.id, entries(assistant(TextContent(text="hi")), ids=["a1"])
        )
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="second")]), ids=["u2"]),
        )

        listed = await store.list(cwd=CWD)
        assert listed[0].first_user_text == "first"
        await store.close()

    asyncio.run(scenario())
