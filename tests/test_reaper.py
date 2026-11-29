"""Recovery for runs whose process died: fail the run, close the tool round."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta

from app.agent.reaper import reap_dead_runs
from app.core.messages import (
    AssistantMessage,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
)
from app.store import RunEvent, RunState, validate_payload
from app.store.events_postgres import PostgresEventStore
from app.store.input_postgres import PostgresInputStore
from app.store.lease_postgres import PostgresLeaseStore
from app.store.session_postgres import PostgresSessionStore
from tests.fakes import (
    FixedClock,
    InMemorySessionStore,
    SequenceIds,
    assistant,
    entries,
)
from tests.pg import postgres


class FakeRunStore:
    """The `run` projection and its event log, without a database."""

    def __init__(self) -> None:
        self.runs: dict[str, RunState] = {}
        self.events: dict[str, list[RunEvent]] = {}

    def add(self, run: RunState, events: list[RunEvent]) -> None:
        self.runs[run.id] = run
        self.events[run.id] = list(events)

    async def list_running(self) -> list[RunState]:
        return [
            run
            for run in sorted(
                self.runs.values(), key=lambda item: (item.started_at, item.id)
            )
            if run.status == "running"
        ]

    async def read_run(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        limit: int | None = None,
    ) -> list[RunEvent]:
        events = [
            event for event in self.events.get(run_id, []) if event.seq > after_seq
        ]
        return events if limit is None else events[:limit]

    async def append(self, events: list[RunEvent]) -> None:
        for event in events:
            self.events.setdefault(event.run_id, []).append(event)
            run = self.runs[event.run_id]
            status = "failed" if event.type == "run_failed" else run.status
            self.runs[event.run_id] = replace(
                run,
                status=status,
                last_seq=max(run.last_seq, event.seq),
                finished_at=event.timestamp if status != "running" else None,
                error_message=(
                    event.payload.get("error_message") if status == "failed" else None
                ),
            )


def event(seq: int, kind: str, **payload: object) -> RunEvent:
    return RunEvent(
        type=kind,  # type: ignore[arg-type]
        session_id="s1",
        run_id="r1",
        seq=seq,
        payload=validate_payload(kind, dict(payload)),  # type: ignore[arg-type]
    )


def trace(assistant_id: str = "a1") -> list[RunEvent]:
    user = UserMessage(content="go")
    pending = assistant(
        TextContent(text="working"),
        ToolCallContent(id="c1", name="look", arguments={"path": "a.txt"}),
        ToolCallContent(id="c2", name="change", arguments={"path": "b.txt"}),
        stop_reason="tool_use",
    )
    return [
        event(
            1,
            "run_started",
            agent="tester",
            input="go",
            request={"system_prompt": "test"},
            current_entry_id=None,
        ),
        event(2, "turn_start", step=1),
        event(3, "message_start", step=1, message_id="u1", message=user),
        event(4, "message_end", step=1, message_id="u1", message=user),
        event(5, "turn_start", step=2),
        event(
            6,
            "message_end",
            step=2,
            message_id=assistant_id,
            message=pending,
        ),
        event(
            7,
            "tool_started",
            step=2,
            tool_call_id="c1",
            tool_name="look",
            arguments={"path": "a.txt"},
        ),
        event(
            8,
            "tool_finished",
            step=2,
            tool_call_id="c1",
            tool_name="look",
            message_id="t1",
            is_error=False,
            content="seen",
            duration_ms=1.0,
        ),
        event(
            9,
            "tool_started",
            step=2,
            tool_call_id="c2",
            tool_name="change",
            arguments={"path": "b.txt"},
        ),
    ]


def run_state(clock: FixedClock, *, status: str = "running") -> RunState:
    moment = clock.now()
    return RunState(
        id="r1",
        session_id="s1",
        status=status,  # type: ignore[arg-type]
        last_seq=9,
        started_at=moment - timedelta(minutes=1),
        updated_at=moment - timedelta(minutes=1),
    )


def test_a_dead_run_is_failed_and_its_half_round_is_completed() -> None:
    async def scenario() -> None:
        clock = FixedClock()
        store = InMemorySessionStore(clock=clock, ids=SequenceIds("entry"))
        await store.ensure("s1", agent="tester")
        await store.append("s1", entries(UserMessage(content="go"), ids=["u1"]))
        await store.append(
            "s1",
            entries(
                assistant(
                    TextContent(text="working"),
                    ToolCallContent(id="c1", name="look", arguments={"path": "a.txt"}),
                    ToolCallContent(
                        id="c2", name="change", arguments={"path": "b.txt"}
                    ),
                    stop_reason="tool_use",
                ),
                ids=["a1"],
            ),
        )
        await store.append(
            "s1",
            entries(
                ToolResultMessage(tool_call_id="c1", tool_name="look", content="seen"),
                ids=["t1"],
            ),
        )

        # The process took the lease, wrote one result, and died.
        await store.leases.acquire("s1", holder="dead", ttl_s=1.0)
        clock.advance(5)
        runs = FakeRunStore()
        runs.add(run_state(clock), trace())

        reaped = await reap_dead_runs(
            store=store,
            leases=store.leases,
            inputs=store.inputs,
            events=runs,
            ids=SequenceIds("reap"),
            clock=clock,
        )

        assert [(item.run_id, item.failed_tool_calls) for item in reaped] == [("r1", 1)]
        assert runs.runs["r1"].status == "failed"
        assert runs.runs["r1"].last_seq == 10
        assert runs.events["r1"][-1].type == "run_failed"
        assert "lease expired" in runs.runs["r1"].error_message

        path = await store.path("s1")
        assert [entry.kind for entry in path] == [
            "user",
            "assistant",
            "toolResult",
            "toolResult",
        ]
        reply = path[1].message
        assert isinstance(reply, AssistantMessage)
        assert [call.id for call in reply.tool_calls] == ["c1", "c2"]
        assert path[2].message.tool_call_id == "c1"
        assert path[2].message.content == "seen"
        assert path[3].message.tool_call_id == "c2"
        assert path[3].message.is_error is True
        assert "did not finish" in path[3].message.content

        assert await store.leases.live("s1") is None

    asyncio.run(scenario())


def test_a_dead_run_leaves_its_queued_messages_answered() -> None:
    async def scenario() -> None:
        clock = FixedClock()
        store = InMemorySessionStore(clock=clock, ids=SequenceIds("entry"))
        await store.ensure("s1", agent="tester")
        await store.leases.acquire("s1", holder="dead", ttl_s=1.0)
        queued = await store.inputs.push("s1", "steering", "never seen")
        clock.advance(5)
        runs = FakeRunStore()
        runs.add(run_state(clock), trace())

        await reap_dead_runs(
            store=store,
            leases=store.leases,
            inputs=store.inputs,
            events=runs,
            ids=SequenceIds("reap"),
            clock=clock,
        )

        # Nobody will run this session again to close the queue; the reaper does.
        settled = await store.inputs.get("s1", queued.id)
        assert settled is not None
        assert (settled.status, settled.reason) == ("unanswered", "aborted")

    asyncio.run(scenario())


def test_a_run_that_died_before_storing_the_answer_writes_the_whole_round() -> None:
    async def scenario() -> None:
        clock = FixedClock()
        store = InMemorySessionStore(clock=clock, ids=SequenceIds("entry"))
        await store.ensure("s1", agent="tester")
        await store.append("s1", entries(UserMessage(content="go"), ids=["u1"]))
        await store.leases.acquire("s1", holder="dead", ttl_s=1.0)
        clock.advance(5)
        runs = FakeRunStore()
        runs.add(run_state(clock), trace())

        reaped = await reap_dead_runs(
            store=store,
            leases=store.leases,
            inputs=store.inputs,
            events=runs,
            ids=SequenceIds("reap"),
            clock=clock,
        )

        assert [(item.run_id, item.failed_tool_calls) for item in reaped] == [("r1", 2)]
        path = await store.path("s1")
        assert [entry.kind for entry in path] == [
            "user",
            "assistant",
            "toolResult",
            "toolResult",
        ]
        assert [entry.id for entry in path[1:]] == ["a1", "reap-1", "reap-2"]
        assert all(
            isinstance(entry.message, ToolResultMessage) and entry.message.is_error
            for entry in path[2:]
        )

    asyncio.run(scenario())


def test_a_run_on_an_abandoned_branch_does_not_rewrite_the_new_head() -> None:
    async def scenario() -> None:
        clock = FixedClock()
        store = InMemorySessionStore(clock=clock, ids=SequenceIds("entry"))
        await store.ensure("s1", agent="tester")
        await store.append("s1", entries(UserMessage(content="go"), ids=["u1"]))
        await store.append(
            "s1",
            entries(
                assistant(
                    ToolCallContent(id="c1", name="look", arguments={"path": "a.txt"}),
                    ToolCallContent(
                        id="c2", name="change", arguments={"path": "b.txt"}
                    ),
                    stop_reason="tool_use",
                ),
                ids=["a1"],
            ),
        )
        await store.append(
            "s1",
            entries(
                ToolResultMessage(tool_call_id="c1", tool_name="look", content="seen"),
                ids=["t1"],
            ),
        )
        # Someone moved the head before the dead run was reaped.
        await store.move_to("s1", "u1")
        await store.append(
            "s1", entries(UserMessage(content="another branch"), ids=["u2"])
        )

        await store.leases.acquire("s1", holder="dead", ttl_s=1.0)
        clock.advance(5)
        runs = FakeRunStore()
        runs.add(run_state(clock), trace())

        reaped = await reap_dead_runs(
            store=store,
            leases=store.leases,
            inputs=store.inputs,
            events=runs,
            ids=SequenceIds("reap"),
            clock=clock,
        )

        assert [(item.run_id, item.failed_tool_calls) for item in reaped] == [("r1", 0)]
        assert [entry.id for entry in await store.path("s1")] == ["u1", "u2"]
        abandoned = await store.path("s1", up_to="t1")
        assert [entry.id for entry in abandoned] == ["u1", "a1", "t1"]
        assert runs.runs["r1"].status == "failed"

    asyncio.run(scenario())


def test_an_unstored_round_is_not_rebuilt_on_a_later_branch() -> None:
    async def scenario() -> None:
        clock = FixedClock()
        store = InMemorySessionStore(clock=clock, ids=SequenceIds("entry"))
        await store.ensure("s1", agent="tester")
        await store.append("s1", entries(UserMessage(content="go"), ids=["u1"]))
        # The process died before the answer was stored, then the head moved.
        await store.append(
            "s1", entries(UserMessage(content="another branch"), ids=["u2"])
        )
        await store.leases.acquire("s1", holder="dead", ttl_s=1.0)
        clock.advance(5)
        runs = FakeRunStore()
        runs.add(run_state(clock), trace())

        reaped = await reap_dead_runs(
            store=store,
            leases=store.leases,
            inputs=store.inputs,
            events=runs,
            ids=SequenceIds("reap"),
            clock=clock,
        )

        assert [(item.run_id, item.failed_tool_calls) for item in reaped] == [("r1", 0)]
        assert [entry.id for entry in await store.path("s1")] == ["u1", "u2"]
        assert runs.runs["r1"].status == "failed"

    asyncio.run(scenario())


def test_a_run_whose_lease_is_live_is_left_alone() -> None:
    async def scenario() -> None:
        clock = FixedClock()
        store = InMemorySessionStore(clock=clock, ids=SequenceIds("entry"))
        await store.ensure("s1", agent="tester")
        await store.append("s1", entries(UserMessage(content="go"), ids=["u1"]))
        await store.leases.acquire("s1", holder="alive", ttl_s=60.0)
        runs = FakeRunStore()
        runs.add(run_state(clock), trace())
        before = await store.path("s1")

        reaped = await reap_dead_runs(
            store=store,
            leases=store.leases,
            inputs=store.inputs,
            events=runs,
            ids=SequenceIds("reap"),
            clock=clock,
        )

        assert reaped == []
        assert runs.runs["r1"].status == "running"
        assert [item.type for item in runs.events["r1"]].count("run_failed") == 0
        assert await store.path("s1") == before

    asyncio.run(scenario())


def test_a_finished_run_is_not_reaped() -> None:
    async def scenario() -> None:
        clock = FixedClock()
        store = InMemorySessionStore(clock=clock, ids=SequenceIds("entry"))
        await store.ensure("s1", agent="tester")
        runs = FakeRunStore()
        runs.add(run_state(clock, status="completed"), trace())

        reaped = await reap_dead_runs(
            store=store,
            leases=store.leases,
            inputs=store.inputs,
            events=runs,
            ids=SequenceIds("reap"),
            clock=clock,
        )

        assert reaped == []

    asyncio.run(scenario())


def test_a_run_whose_session_was_deleted_is_still_failed() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresSessionStore(database)
            leases = PostgresLeaseStore(database)
            event_store = PostgresEventStore(database)
            await event_store.append(trace())

            reaped = await reap_dead_runs(
                store=store,
                leases=leases,
                inputs=PostgresInputStore(database),
                events=event_store,
            )

            assert [(item.run_id, item.failed_tool_calls) for item in reaped] == [
                ("r1", 0)
            ]
            state = await event_store.read_run_state("r1")
            assert state is not None
            assert state.status == "failed"

    asyncio.run(scenario())


def test_postgres_finds_the_running_run_and_the_expired_lease() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresSessionStore(database)
            leases = PostgresLeaseStore(database)
            event_store = PostgresEventStore(database)
            await store.ensure("s1", agent="tester")
            await store.append("s1", entries(UserMessage(content="go"), ids=["u1"]))
            await event_store.append(trace())
            async with database.transaction() as connection:
                await connection.execute(
                    "insert into session_lease "
                    "(session_id, holder, epoch, expires_at) "
                    "values ('s1', 'dead', 1, now() - interval '1 minute')"
                )

            reaped = await reap_dead_runs(
                store=store,
                leases=leases,
                inputs=PostgresInputStore(database),
                events=event_store,
            )

            assert [(item.run_id, item.failed_tool_calls) for item in reaped] == [
                ("r1", 2)
            ]
            state = await event_store.read_run_state("r1")
            assert state.status == "failed"
            path = await store.path("s1")
            assert [entry.kind for entry in path] == [
                "user",
                "assistant",
                "toolResult",
                "toolResult",
            ]
            assert all(
                isinstance(entry.message, ToolResultMessage) and entry.message.is_error
                for entry in path[2:]
            )
            assert await leases.live("s1") is None

    asyncio.run(scenario())
