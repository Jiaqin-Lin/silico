"""The file store: one JSONL file per session, append-only and locked."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import app.store.session_file as session_file
from app.core.messages import (
    AssistantMessage,
    ImageContent,
    TextContent,
    UserMessage,
    content_text,
)
from app.store import (
    BranchSummaryEntry,
    BrokenSession,
    CompactionEntry,
    ContextEditEntry,
    FileSessionStore,
    IncompatibleSession,
    MessageEntry,
    ModelChangeEntry,
    SessionInfoEntry,
    SessionLocked,
    SessionWriteError,
    ThinkingLevelChangeEntry,
    encode_cwd,
    project,
)
from tests.fakes import FixedClock, entries, sequence_timestamp

CWD = "/Users/reuben/科研"


def rows(store: FileSessionStore, cwd: str) -> list[Path]:
    return sorted((store._root / encode_cwd(cwd)).glob("*.jsonl"))


def test_the_directory_name_keeps_the_workspace_readable() -> None:
    assert encode_cwd(CWD) == "--Users-reuben-科研--"
    assert encode_cwd("/") == "--root--"

    long = "/" + "a" * 300
    name = encode_cwd(long)

    assert name.startswith("--") and name.endswith("--")
    assert len(name.encode()) <= 255
    assert hashlib.sha256(long.encode()).hexdigest()[:8] in name


def test_create_writes_nothing_until_the_first_append(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = FileSessionStore(tmp_path, clock=FixedClock())
        record = await store.create(agent="tester", cwd=CWD)

        assert rows(store, CWD) == []
        assert await store.path(record.id) == []

        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="hi")]), ids=["u1"]),
        )

        files = rows(store, CWD)
        assert len(files) == 1
        assert re.fullmatch(
            rf"\d{{8}}T\d{{6}}\d{{3}}Z_{record.id}\.jsonl", files[0].name
        )
        lines = files[0].read_text().splitlines()
        header = json.loads(lines[0])
        assert header == {
            "type": "session",
            "version": 3,
            "id": record.id,
            "timestamp": "2024-01-01T12:00:00Z",
            "cwd": CWD,
            "agent": "tester",
        }
        assert json.loads(lines[1])["id"] == "u1"
        await store.close()

    asyncio.run(scenario())


def test_opening_after_close_finds_the_same_history(tmp_path: Path) -> None:
    async def scenario() -> None:
        cwd = str(tmp_path / "work")
        store = FileSessionStore(tmp_path)
        record = await store.create(agent="tester", cwd=cwd)
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="hi")]), ids=["u1"]),
        )
        await store.append(
            record.id,
            entries(
                AssistantMessage(
                    content=[TextContent(text="hello")], model="test-model"
                ),
                ids=["a1"],
            ),
        )
        await store.close()

        reopened = FileSessionStore(tmp_path)
        found = await reopened.find(cwd=cwd, session_id=record.id)

        assert found is not None
        assert [entry.id for entry in await reopened.path(record.id)] == ["u1", "a1"]
        await reopened.close()

    asyncio.run(scenario())


def test_a_missing_final_newline_is_repaired_without_rewriting(tmp_path: Path) -> None:
    async def scenario() -> None:
        cwd = str(tmp_path / "work")
        store = FileSessionStore(tmp_path)
        record = await store.create(agent="tester", cwd=cwd)
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="one")]), ids=["u1"]),
        )
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="two")]), ids=["u2"]),
        )
        path = rows(store, cwd)[0]
        original = path.read_bytes()
        path.write_bytes(original[:-1])
        await store.close()

        reopened = FileSessionStore(tmp_path)
        await reopened.find(cwd=cwd, session_id=record.id)

        assert path.read_bytes() == original
        assert [entry.id for entry in await reopened.path(record.id)] == ["u1", "u2"]
        await reopened.close()

    asyncio.run(scenario())


def test_a_half_written_last_line_is_skipped_and_the_file_stays_appendable(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        cwd = str(tmp_path / "work")
        store = FileSessionStore(tmp_path)
        record = await store.create(agent="tester", cwd=cwd)
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="one")]), ids=["u1"]),
        )
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="two")]), ids=["u2"]),
        )
        path = rows(store, cwd)[0]
        data = path.read_bytes()
        path.write_bytes(data[:-8])
        await store.close()

        reopened = FileSessionStore(tmp_path)
        await reopened.find(cwd=cwd, session_id=record.id)

        assert [entry.id for entry in await reopened.path(record.id)] == ["u1"]
        assert path.read_bytes().endswith(b"\n")

        await reopened.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="three")]), ids=["u3"]),
        )
        await reopened.close()

        again = FileSessionStore(tmp_path)
        await again.find(cwd=cwd, session_id=record.id)
        assert [entry.id for entry in await again.path(record.id)] == ["u1", "u3"]
        await again.close()

    asyncio.run(scenario())


def test_a_bad_line_in_the_middle_is_skipped(tmp_path: Path) -> None:
    async def scenario() -> None:
        cwd = str(tmp_path / "work")
        store = FileSessionStore(tmp_path)
        record = await store.create(agent="tester", cwd=cwd)
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="one")]), ids=["u1"]),
        )
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="two")]), ids=["u2"]),
        )
        path = rows(store, cwd)[0]
        lines = path.read_text().splitlines()
        path.write_text("\n".join([lines[0], lines[1], "not json", lines[2]]) + "\n")
        await store.close()

        reopened = FileSessionStore(tmp_path)
        await reopened.find(cwd=cwd, session_id=record.id)

        assert [entry.id for entry in await reopened.path(record.id)] == ["u1", "u2"]
        await reopened.close()

    asyncio.run(scenario())


def test_a_missing_parent_ends_the_history_there(tmp_path: Path) -> None:
    async def scenario() -> None:
        cwd = str(tmp_path / "work")
        store = FileSessionStore(tmp_path)
        record = await store.create(agent="tester", cwd=cwd)
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="one")]), ids=["u1"]),
        )
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="two")]), ids=["u2"]),
        )
        path = rows(store, cwd)[0]
        lines = path.read_text().splitlines()
        second = json.loads(lines[2])
        second["parent_id"] = "missing"
        path.write_text("\n".join([lines[0], lines[1], json.dumps(second)]) + "\n")
        await store.close()

        reopened = FileSessionStore(tmp_path)
        await reopened.find(cwd=cwd, session_id=record.id)

        assert [entry.id for entry in await reopened.path(record.id)] == ["u2"]
        await reopened.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="three")]), ids=["u3"]),
        )
        assert [entry.id for entry in await reopened.path(record.id)] == ["u2", "u3"]
        await reopened.close()

    asyncio.run(scenario())


def test_a_repeated_id_keeps_the_first_entry(tmp_path: Path) -> None:
    async def scenario() -> None:
        cwd = str(tmp_path / "work")
        store = FileSessionStore(tmp_path)
        record = await store.create(agent="tester", cwd=cwd)
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="one")]), ids=["u1"]),
        )
        path = rows(store, cwd)[0]
        lines = path.read_text().splitlines()
        path.write_text("\n".join([*lines, lines[1]]) + "\n")
        await store.close()

        reopened = FileSessionStore(tmp_path)
        await reopened.find(cwd=cwd, session_id=record.id)

        assert [entry.id for entry in await reopened.path(record.id)] == ["u1"]
        await reopened.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("header", "error"),
    [
        ({"type": "session", "version": 4}, IncompatibleSession),
        ({"type": "session"}, BrokenSession),
        ({"type": "entry", "version": 1}, BrokenSession),
        ({"type": "session", "version": 1, "id": "s1"}, BrokenSession),
    ],
)
def test_a_bad_header_is_refused(
    tmp_path: Path, header: dict[str, object], error: type[Exception]
) -> None:
    async def scenario() -> None:
        directory = tmp_path / encode_cwd(CWD)
        directory.mkdir(parents=True)
        (directory / "20240101T000000000Z_s1.jsonl").write_text(
            json.dumps(header) + "\n"
        )
        store = FileSessionStore(tmp_path)

        with pytest.raises(error):
            await store.find(cwd=CWD, session_id="s1")

        await store.close()

    asyncio.run(scenario())


def test_find_only_reads_the_given_workspace_directory(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = FileSessionStore(tmp_path)
        record = await store.create(agent="tester", cwd=CWD)
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="hi")]), ids=["u1"]),
        )
        await store.close()

        other = FileSessionStore(tmp_path)

        assert await other.find(cwd="/somewhere/else", session_id=record.id) is None
        await other.close()

    asyncio.run(scenario())


def test_a_second_opener_is_blocked_until_the_first_closes(tmp_path: Path) -> None:
    async def scenario() -> None:
        cwd = str(tmp_path / "work")
        first = FileSessionStore(tmp_path)
        record = await first.create(agent="tester", cwd=cwd)
        await first.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="hi")]), ids=["u1"]),
        )

        second = FileSessionStore(tmp_path)
        with pytest.raises(SessionLocked):
            await second.find(cwd=cwd, session_id=record.id)

        await first.close()
        found = await second.find(cwd=cwd, session_id=record.id)

        assert found is not None
        await second.close()

    asyncio.run(scenario())


def test_list_uses_the_latest_name_and_delete_removes_the_file(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        cwd = str(tmp_path / "work")
        store = FileSessionStore(tmp_path)
        old = await store.create(agent="tester", cwd=cwd)
        await store.append(
            old.id, entries(UserMessage(content=[TextContent(text="one")]), ids=["u1"])
        )
        new = await store.create(agent="tester", cwd=cwd)
        await store.append(
            new.id, entries(UserMessage(content=[TextContent(text="two")]), ids=["u2"])
        )
        await store.append(
            new.id,
            [
                SessionInfoEntry(
                    id="name-1",
                    parent_id=None,
                    timestamp=sequence_timestamp(),
                    name="文献综述",
                )
            ],
        )
        await store.close()

        reopened = FileSessionStore(tmp_path)
        listed = await reopened.list(cwd=cwd)

        assert {record.id for record in listed} == {old.id, new.id}
        assert (
            next(record.name for record in listed if record.id == new.id) == "文献综述"
        )
        assert len(await reopened.list(cwd=cwd, limit=1)) == 1
        with pytest.raises(ValueError):
            await reopened.list(cwd=cwd, limit=0)

        await reopened.delete(cwd=cwd, session_id=old.id)

        assert [record.id for record in await reopened.list(cwd=cwd)] == [new.id]
        await reopened.close()

    asyncio.run(scenario())


def test_list_narrows_to_the_sessions_of_one_agent(tmp_path: Path) -> None:
    async def scenario() -> None:
        cwd = str(tmp_path / "work")
        store = FileSessionStore(tmp_path)
        writer = await store.create(agent="writer", cwd=cwd)
        await store.append(
            writer.id,
            entries(UserMessage(content=[TextContent(text="one")]), ids=["w1"]),
        )
        tester = await store.create(agent="tester", cwd=cwd)
        await store.append(
            tester.id,
            entries(UserMessage(content=[TextContent(text="two")]), ids=["t1"]),
        )

        assert [record.id for record in await store.list(cwd=cwd, agent="writer")] == [
            writer.id
        ]
        assert [record.id for record in await store.list(cwd=cwd, agent="tester")] == [
            tester.id
        ]
        assert await store.list(cwd=cwd, agent="retired") == []
        assert {record.id for record in await store.list(cwd=cwd)} == {
            writer.id,
            tester.id,
        }
        await store.close()

    asyncio.run(scenario())


def test_delete_refuses_a_file_another_opener_holds(tmp_path: Path) -> None:
    async def scenario() -> None:
        cwd = str(tmp_path / "work")
        first = FileSessionStore(tmp_path)
        record = await first.create(agent="tester", cwd=cwd)
        await first.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="hi")]), ids=["u1"]),
        )

        second = FileSessionStore(tmp_path)
        with pytest.raises(SessionLocked):
            await second.delete(cwd=cwd, session_id=record.id)

        await first.close()
        await second.close()

    asyncio.run(scenario())


def test_every_entry_type_round_trips(tmp_path: Path) -> None:
    async def scenario() -> None:
        cwd = str(tmp_path / "work")
        store = FileSessionStore(tmp_path, clock=FixedClock())
        record = await store.create(agent="tester", cwd=cwd)
        added = await store.append(
            record.id,
            entries(
                UserMessage(content=[TextContent(text="the question")]),
                AssistantMessage(
                    content=[TextContent(text="the answer")], model="test-model"
                ),
                ids=["u1", "a1"],
            ),
        )
        added += await store.append(
            record.id,
            [
                CompactionEntry(
                    id="c1",
                    parent_id=None,
                    timestamp=sequence_timestamp(),
                    summary="the compacted part",
                    first_kept_entry_id="u1",
                    tokens_before=100,
                    tokens_after=40,
                    reason="threshold",
                    read_files=["a.txt"],
                    modified_files=["b.txt"],
                ),
                BranchSummaryEntry(
                    id="b1",
                    parent_id=None,
                    timestamp=sequence_timestamp(),
                    summary="the other branch",
                    from_id="a1",
                    read_files=["c.txt"],
                    modified_files=["d.txt"],
                ),
                ModelChangeEntry(
                    id="m1",
                    parent_id=None,
                    timestamp=sequence_timestamp(),
                    model="anthropic/claude-sonnet-4",
                ),
                ThinkingLevelChangeEntry(
                    id="t1",
                    parent_id=None,
                    timestamp=sequence_timestamp(),
                    level="high",
                ),
                SessionInfoEntry(
                    id="s1",
                    parent_id=None,
                    timestamp=sequence_timestamp(),
                    name="文献综述",
                ),
                ContextEditEntry(
                    id="e1",
                    parent_id=None,
                    timestamp=sequence_timestamp(),
                    target_id="a1",
                ),
            ],
        )
        expected = await store.path(record.id)
        assert expected == added
        await store.close()

        reopened = FileSessionStore(tmp_path)
        found = await reopened.find(cwd=cwd, session_id=record.id)

        assert found is not None
        assert found.name == "文献综述"
        assert await reopened.path(record.id) == expected
        await reopened.close()

    asyncio.run(scenario())


def test_compaction_and_context_edits_project_after_a_reload(tmp_path: Path) -> None:
    async def scenario() -> None:
        cwd = str(tmp_path / "work")
        store = FileSessionStore(tmp_path)
        record = await store.create(agent="tester", cwd=cwd)
        await store.append(
            record.id,
            entries(
                UserMessage(content=[TextContent(text="first question")]),
                AssistantMessage(
                    content=[TextContent(text="first answer")], model="test-model"
                ),
                UserMessage(content=[TextContent(text="second question")]),
                AssistantMessage(
                    content=[TextContent(text="second answer")], model="test-model"
                ),
                ids=["u1", "a1", "u2", "a2"],
            ),
        )
        await store.append(
            record.id,
            [
                ContextEditEntry(
                    id="e1",
                    parent_id=None,
                    timestamp=sequence_timestamp(),
                    target_id="a1",
                ),
                CompactionEntry(
                    id="c1",
                    parent_id=None,
                    timestamp=sequence_timestamp(),
                    summary="the summary",
                    first_kept_entry_id="u2",
                    tokens_before=100,
                ),
            ],
        )
        await store.close()

        reopened = FileSessionStore(tmp_path)
        await reopened.find(cwd=cwd, session_id=record.id)
        messages = project(await reopened.path(record.id))

        assert [message.role for message in messages] == [
            "compactionSummary",
            "user",
            "assistant",
        ]
        assert messages[0].summary == "the summary"
        assert content_text(messages[1].content) == "second question"
        await reopened.close()

    asyncio.run(scenario())


def test_a_compaction_written_before_the_audit_fields_still_reads(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        cwd = "/work"
        directory = tmp_path / encode_cwd(cwd)
        directory.mkdir(parents=True)
        (directory / "20240101T000000000Z_s1.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "session",
                            "version": 2,
                            "id": "s1",
                            "timestamp": "2024-01-01T12:00:00Z",
                            "cwd": cwd,
                            "agent": "tester",
                        }
                    ),
                    json.dumps(
                        {
                            "type": "compaction",
                            "id": "c1",
                            "parent_id": None,
                            "timestamp": "2024-01-01T12:00:01Z",
                            "summary": "the summary",
                            "first_kept_entry_id": "u1",
                            "tokens_before": 100,
                        }
                    ),
                ]
            )
            + "\n"
        )
        store = FileSessionStore(tmp_path)
        found = await store.find(cwd=cwd, session_id="s1")

        assert found is not None
        entry = (await store.path("s1"))[0]
        assert isinstance(entry, CompactionEntry)
        # Written before the fields existed, so nobody knows why it happened.
        assert entry.reason is None
        assert entry.tokens_after is None
        await store.close()

    asyncio.run(scenario())


def test_a_context_edit_that_replaces_content_is_refused(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = FileSessionStore(tmp_path)
        record = await store.create(agent="tester", cwd="/work")
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="hi")]), ids=["u1"]),
        )
        edit = ContextEditEntry(
            id="e1",
            parent_id=None,
            timestamp=sequence_timestamp(),
            target_id="u1",
            replacement="changed",  # type: ignore[arg-type]
        )

        with pytest.raises(ValueError, match="replacement"):
            await store.append(record.id, [edit])

        assert [entry.id for entry in await store.path(record.id)] == ["u1"]
        await store.close()

    asyncio.run(scenario())


def test_a_failed_append_is_truncated_and_the_next_one_is_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        cwd = str(tmp_path / "work")
        store = FileSessionStore(tmp_path)
        record = await store.create(agent="tester", cwd=cwd)
        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="one")]), ids=["u1"]),
        )
        path = rows(store, cwd)[0]

        original = session_file.os.fsync
        calls = 0

        def failing_fsync(fd: int) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("disk full")
            original(fd)

        monkeypatch.setattr(session_file.os, "fsync", failing_fsync)

        with pytest.raises(SessionWriteError):
            await store.append(
                record.id,
                entries(UserMessage(content=[TextContent(text="two")]), ids=["u2"]),
            )

        assert path.read_bytes().endswith(b"\n")
        assert [entry.id for entry in await store.path(record.id)] == ["u1"]

        await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="three")]), ids=["u3"]),
        )
        await store.close()

        reopened = FileSessionStore(tmp_path)
        await reopened.find(cwd=cwd, session_id=record.id)
        assert [entry.id for entry in await reopened.path(record.id)] == ["u1", "u3"]
        await reopened.close()

    asyncio.run(scenario())


def test_entries_get_the_store_clock_and_the_current_leaf(tmp_path: Path) -> None:
    async def scenario() -> None:
        moment = datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
        clock = FixedClock(moment)
        store = FileSessionStore(tmp_path, clock=clock)
        record = await store.create(agent="tester", cwd="/work")

        first = await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="one")]), ids=["u1"]),
        )
        clock.advance(1)
        second = await store.append(
            record.id,
            entries(UserMessage(content=[TextContent(text="two")]), ids=["u2"]),
        )

        assert first[0].timestamp == moment
        assert first[0].parent_id is None
        assert second[0].timestamp == moment + timedelta(seconds=1)
        assert second[0].parent_id == "u1"
        assert await store.leaf(record.id) == "u2"
        await store.set_leaf(record.id, "u1")
        assert await store.leaf(record.id) == "u1"
        await store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2, 3])
def test_a_session_with_only_a_header_opens_empty(tmp_path: Path, version: int) -> None:
    async def scenario() -> None:
        cwd = "/work"
        directory = tmp_path / encode_cwd(cwd)
        directory.mkdir(parents=True)
        (directory / "20240101T000000000Z_s1.jsonl").write_text(
            json.dumps(
                {
                    "type": "session",
                    "version": version,
                    "id": "s1",
                    "timestamp": "2024-01-01T12:00:00Z",
                    "cwd": cwd,
                    "agent": "tester",
                }
            )
            + "\n"
        )
        store = FileSessionStore(tmp_path)
        found = await store.find(cwd=cwd, session_id="s1")

        assert found is not None
        assert await store.path("s1") == []
        await store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2, 3])
def test_a_text_only_message_written_as_a_string_reads_as_one_block(
    tmp_path: Path, version: int
) -> None:
    async def scenario() -> None:
        directory = tmp_path / encode_cwd(CWD)
        directory.mkdir(parents=True)
        (directory / "20240101T000000000Z_s1.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "session",
                            "version": version,
                            "id": "s1",
                            "timestamp": "2024-01-01T12:00:00Z",
                            "cwd": CWD,
                            "agent": "tester",
                        }
                    ),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "u1",
                            "parent_id": None,
                            "timestamp": "2024-01-01T12:00:01Z",
                            "message": {"role": "user", "content": "old question"},
                        }
                    ),
                ]
            )
            + "\n"
        )
        store = FileSessionStore(tmp_path)

        found = await store.find(cwd=CWD, session_id="s1")
        assert found is not None
        path = await store.path("s1")
        assert isinstance(path[0], MessageEntry)
        assert path[0].message.content == [TextContent(text="old question")]
        await store.close()

    asyncio.run(scenario())


def test_an_image_block_survives_the_file(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = FileSessionStore(tmp_path)
        record = await store.create(agent="tester", cwd=CWD)
        image = ImageContent(data="aGVsbG8=", mime_type="image/png")
        await store.append(
            record.id,
            [
                MessageEntry.of(
                    UserMessage(content=[TextContent(text="look"), image]),
                    entry_id="u1",
                )
            ],
        )

        stored = await store.path(record.id)

        assert stored[0].message.content == [TextContent(text="look"), image]
        assert "aGVsbG8=" in rows(store, CWD)[0].read_text(encoding="utf-8")
        await store.close()

    asyncio.run(scenario())
