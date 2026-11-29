"""One set of rules, checked against both stores.

The Postgres cases skip when the database is not reachable; the in-memory cases
always run, so the contract is still verified on a bare checkout.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from app.core.messages import (
    AssistantMessage,
    BranchSummaryMessage,
    CompactionSummaryMessage,
    TextContent,
    ThinkingContent,
    ToolCallContent,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from app.store import (
    EntryConflict,
    SessionStore,
    UnknownEntry,
    UnknownSession,
)
from app.store.session_postgres import PostgresSessionStore
from tests.fakes import (
    FixedClock,
    InMemorySessionStore,
    branch_row,
    compaction_row,
    entries,
)
from tests.pg import postgres

Scene = Callable[[SessionStore], Awaitable[None]]


def run(backend: str, scene: Scene, **options: object) -> None:
    async def execute() -> None:
        if backend == "memory":
            await scene(InMemorySessionStore(**options))  # type: ignore[arg-type]
            return
        async with postgres() as database:
            await scene(PostgresSessionStore(database, **options))  # type: ignore[arg-type]

    asyncio.run(execute())


def user(text: str = "hi") -> UserMessage:
    return UserMessage(content=text)


def answer(text: str) -> AssistantMessage:
    return AssistantMessage(content=[TextContent(text=text)], model="test-model")


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_ensure_creates_once(backend: str) -> None:
    async def scene(store: SessionStore) -> None:
        first = await store.ensure("s1", agent="tester", model="test-model")
        assert first.current_entry_id is None

        # A second call returns what is there, and does not rewrite it.
        again = await store.ensure("s1", agent="someone-else", model="other")
        assert again.agent == "tester"
        assert again.model == "test-model"

        assert (await store.get("s1")).agent == "tester"
        assert await store.get("nope") is None

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_entry_timestamps_come_from_the_store_clock(backend: str) -> None:
    moment = FixedClock().now()

    async def scene(store: SessionStore) -> None:
        await store.ensure("s1", agent="tester")

        stored = await store.append("s1", entries(user(), ids=["u1"]))

        assert stored[0].timestamp == moment

    run(backend, scene, clock=FixedClock(moment))


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_append_chains_and_moves_the_current_entry(backend: str) -> None:
    async def scene(store: SessionStore) -> None:
        await store.ensure("s1", agent="tester")

        first = await store.append("s1", entries(user(), ids=["u1"]))
        assert [(entry.id, entry.parent_id, entry.kind) for entry in first] == [
            ("u1", None, "user")
        ]
        assert (await store.get("s1")).current_entry_id == "u1"

        second = await store.append("s1", entries(answer("hello"), ids=["a1"]))
        assert second[0].parent_id == "u1"
        assert (await store.get("s1")).current_entry_id == "a1"
        assert (await store.get_entry("s1", "a1")).kind == "assistant"

        # Several messages in one call are chained in the order given.
        both = await store.append(
            "s1", entries(user("one"), user("two"), ids=["u2", "u3"])
        )
        assert [(entry.id, entry.parent_id) for entry in both] == [
            ("u2", "a1"),
            ("u3", "u2"),
        ]
        assert (await store.get("s1")).current_entry_id == "u3"

        assert [message.role for message in await store.messages("s1")] == [
            "user",
            "assistant",
            "user",
            "user",
        ]

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_branch_keeps_the_path_it_leaves(backend: str) -> None:
    async def scene(store: SessionStore) -> None:
        await store.ensure("s1", agent="tester")
        await store.append("s1", entries(user(), ids=["u1"]))
        await store.append("s1", entries(answer("first"), ids=["a1"]))

        await store.move_to("s1", "u1")
        assert (await store.get("s1")).current_entry_id == "u1"

        await store.append("s1", entries(answer("second"), ids=["a2"]))
        path = await store.messages("s1")
        assert [message.role for message in path] == ["user", "assistant"]
        assert path[-1].text == "second"

        # The answer that was left behind is still there, reachable by id.
        assert [entry.id for entry in await store.path("s1", up_to="a1")] == [
            "u1",
            "a1",
        ]
        assert (await store.get("s1")).current_entry_id == "a2"

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_appending_an_existing_id_changes_nothing(backend: str) -> None:
    async def scene(store: SessionStore) -> None:
        await store.ensure("s1", agent="tester")
        await store.append("s1", entries(user(), ids=["u1"]))

        again = await store.append("s1", entries(user(), ids=["u1"]))
        assert again == []
        assert len(await store.path("s1")) == 1

        # A later message still grows from the entry that is really there.
        second = await store.append("s1", entries(answer("ok"), ids=["a1"]))
        assert second[0].parent_id == "u1"

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_retrying_an_old_batch_does_not_move_the_current_entry(backend: str) -> None:
    async def scene(store: SessionStore) -> None:
        await store.ensure("s1", agent="tester")
        await store.append("s1", entries(user("one"), ids=["u1"]))
        await store.append("s1", entries(answer("one"), ids=["a1"]))
        await store.append("s1", entries(user("two"), ids=["u2"]))

        assert await store.append("s1", entries(user("one"), ids=["u1"])) == []
        assert (await store.get("s1")).current_entry_id == "u2"
        assert [entry.id for entry in await store.path("s1")] == [
            "u1",
            "a1",
            "u2",
        ]

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_an_id_from_another_session_is_refused(backend: str) -> None:
    async def scene(store: SessionStore) -> None:
        await store.ensure("s1", agent="tester")
        await store.ensure("s2", agent="tester")
        await store.append("s1", entries(user(), ids=["u1"]))

        with pytest.raises(UnknownEntry):
            await store.append("s2", entries(user(), ids=["u1"]))

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_ids_that_do_not_belong_are_refused(backend: str) -> None:
    async def scene(store: SessionStore) -> None:
        with pytest.raises(UnknownSession):
            await store.append("nope", entries(user()))

        await store.ensure("s1", agent="tester")
        await store.append("s1", entries(user(), ids=["u1"]))

        with pytest.raises(UnknownEntry):
            await store.append("s1", entries(user(), ids=["u2"]), parent_id="missing")
        with pytest.raises(UnknownEntry):
            await store.move_to("s1", "missing")
        with pytest.raises(UnknownEntry):
            await store.path("s1", up_to="missing")
        with pytest.raises(UnknownEntry):
            await store.get_entry("s1", "missing")
        with pytest.raises(UnknownSession):
            await store.get_entry("nope", "u1")
        with pytest.raises(ValueError):
            await store.append("s1", entries(user(), ids=["only-one", "for-two"]))

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_stored_message_keeps_what_the_model_said(backend: str) -> None:
    async def scene(store: SessionStore) -> None:
        await store.ensure("s1", agent="tester")
        message = AssistantMessage(
            content=[
                ThinkingContent(thinking="weigh the options"),
                TextContent(text="calling the tool"),
                ToolCallContent(id="c1", name="echo", arguments={"text": "hi"}),
            ],
            model="deepseek/deepseek-flash",
            usage=Usage(input_tokens=3, output_tokens=4, total_tokens=7),
        )
        await store.append("s1", entries(message, ids=["a1"]))

        stored = (await store.messages("s1"))[0]
        assert stored == message
        assert stored.thinking == "weigh the options"
        assert stored.tool_calls[0].arguments == {"text": "hi"}

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_a_compaction_summary_keeps_its_boundary(backend: str) -> None:
    async def scene(store: SessionStore) -> None:
        await store.ensure("s1", agent="tester")
        await store.append("s1", entries(user(), ids=["u1"]))
        summary = compaction_row(
            CompactionSummaryMessage(
                summary="## Goal\nkeep going",
                tokens_before=42,
                first_kept_entry_id="u1",
            ),
            entry_id="c1",
        )
        await store.append("s1", [summary])

        stored = (await store.messages("s1"))[-1]
        assert isinstance(stored, CompactionSummaryMessage)
        assert stored.summary == summary.summary
        assert stored.first_kept_entry_id == summary.first_kept_entry_id
        assert (await store.get_entry("s1", "c1")).kind == "compactionSummary"
        assert [entry.kind for entry in await store.path("s1")] == [
            "user",
            "compactionSummary",
        ]

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_a_tool_result_is_written_once_per_call(backend: str) -> None:
    async def scene(store: SessionStore) -> None:
        await store.ensure("s1", agent="tester")
        result = ToolResultMessage(
            tool_call_id="c1", tool_name="echo", content="echo: hi"
        )
        await store.append("s1", entries(result, ids=["t1"]))

        # The same result under a new entry id is a retry, not a second result.
        again = await store.append(
            "s1",
            entries(
                ToolResultMessage(
                    tool_call_id="c1", tool_name="echo", content="echo: hi"
                ),
                ids=["t2"],
            ),
        )

        assert again == []
        assert [entry.id for entry in await store.path("s1")] == ["t1"]

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_two_results_for_one_tool_call_are_refused(backend: str) -> None:
    async def scene(store: SessionStore) -> None:
        await store.ensure("s1", agent="tester")
        await store.append(
            "s1",
            entries(
                ToolResultMessage(tool_call_id="c1", tool_name="echo", content="one"),
                ids=["t1"],
            ),
        )

        with pytest.raises(EntryConflict):
            await store.append(
                "s1",
                entries(
                    ToolResultMessage(
                        tool_call_id="c1", tool_name="echo", content="two"
                    ),
                    ids=["t2"],
                ),
            )

        assert [entry.id for entry in await store.path("s1")] == ["t1"]

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_a_branch_summary_keeps_its_source(backend: str) -> None:
    async def scene(store: SessionStore) -> None:
        await store.ensure("s1", agent="tester")
        await store.append("s1", entries(user(), ids=["u1"]))
        await store.append("s1", entries(answer("a"), ids=["a1"]))
        summary = branch_row(
            BranchSummaryMessage(
                summary="## Goal\nthe other path",
                from_id="a1",
                read_files=["a.txt"],
                modified_files=["b.txt"],
            ),
            entry_id="b1",
        )
        await store.append("s1", [summary])

        stored = (await store.messages("s1"))[-1]
        assert isinstance(stored, BranchSummaryMessage)
        assert stored.summary == summary.summary
        assert stored.from_id == summary.from_id
        assert (await store.get_entry("s1", "b1")).kind == "branchSummary"

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_delete_removes_the_whole_tree(backend: str) -> None:
    async def scene(store: SessionStore) -> None:
        await store.ensure("s1", agent="tester")
        await store.append("s1", entries(user(), ids=["u1"]))
        await store.delete("s1")

        assert await store.get("s1") is None
        with pytest.raises(UnknownSession):
            await store.path("s1")

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_list_is_most_recently_used_first(backend: str) -> None:
    async def scene(store: SessionStore) -> None:
        await store.ensure("older", agent="tester")
        await asyncio.sleep(0.002)
        await store.ensure("newer", agent="tester")

        records = await store.list()
        assert [record.id for record in records] == ["newer", "older"]
        assert [record.id for record in await store.list(limit=1)] == ["newer"]
        with pytest.raises(ValueError):
            await store.list(limit=0)

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_an_explicit_root_starts_a_new_chain(backend: str) -> None:
    async def scene(store: SessionStore) -> None:
        await store.ensure("s1", agent="tester")
        await store.append("s1", entries(user("first"), ids=["u1"]))
        await store.append("s1", entries(user("second"), ids=["u2"]), parent_id=None)

        assert (await store.get_entry("s1", "u2")).parent_id is None
        assert (await store.get("s1")).current_entry_id == "u2"
        assert [entry.id for entry in await store.path("s1")] == ["u2"]

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_reusing_an_id_for_different_content_is_refused(backend: str) -> None:
    async def scene(store: SessionStore) -> None:
        await store.ensure("s1", agent="tester")
        await store.append("s1", entries(user("one"), ids=["u1"]))

        with pytest.raises(EntryConflict):
            await store.append("s1", entries(user("two"), ids=["u1"]))

        assert (await store.get("s1")).current_entry_id == "u1"
        assert [entry.message.content for entry in await store.path("s1")] == ["one"]

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_an_empty_batch_writes_nothing(backend: str) -> None:
    async def scene(store: SessionStore) -> None:
        await store.ensure("s1", agent="tester")
        assert await store.append("s1", []) == []
        assert (await store.get("s1")).current_entry_id is None

    run(backend, scene)


def test_concurrent_appends_stay_on_one_chain() -> None:
    """同一 session 的两个 append 不能都从旧链尾分叉。"""

    async def scene(store: SessionStore) -> None:
        sessions = [f"s{i}" for i in range(10)]
        for session_id in sessions:
            await store.ensure(session_id, agent="tester")

        await asyncio.gather(
            *(
                store.append(
                    session_id,
                    entries(
                        user(f"{session_id}-{suffix}"),
                        ids=[f"{session_id}-{suffix}"],
                    ),
                )
                for session_id in sessions
                for suffix in ("a", "b")
            )
        )

        for session_id in sessions:
            stored = await store.all_entries(session_id)
            assert len(stored) == 2
            assert stored[0].parent_id is None
            assert stored[1].parent_id == stored[0].id
            assert (await store.get(session_id)).current_entry_id == stored[1].id

    run("postgres", scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_set_model_updates_only_the_model(backend: str) -> None:
    async def scene(store: SessionStore) -> None:
        await store.ensure("s1", agent="tester", model="old")
        await store.set_model("s1", "new")

        record = await store.get("s1")
        assert record.agent == "tester"
        assert record.model == "new"

        with pytest.raises(UnknownSession):
            await store.set_model("nope", "new")

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_duplicate_ids_in_one_batch_are_refused(backend: str) -> None:
    async def scene(store: SessionStore) -> None:
        await store.ensure("s1", agent="tester")
        with pytest.raises(ValueError):
            await store.append("s1", entries(user(), user(), ids=["x", "x"]))

    run(backend, scene)
