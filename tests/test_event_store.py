"""The trace in Postgres: the rows, and what a second write of one id does.

`test_event_sink.py` covers when a batch is written. This covers what lands.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from app.store import InvalidEvent, RunEvent
from app.store.events_postgres import PostgresEventStore
from tests.fakes import make_payload
from tests.pg import postgres


def event(kind: str = "run_started", seq: int = 1) -> RunEvent:
    payload = make_payload(kind)
    if kind == "turn_end":
        payload["step"] = 2
    return RunEvent(
        type=kind,
        session_id="s1",
        run_id="r1",
        seq=seq,
        payload=payload,
    )


def test_written_events_come_back_in_order() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresEventStore(database)
            await store.append([event(seq=1), event("turn_end", seq=2)])

            stored = await store.read_run("r1")

            assert [e.seq for e in stored] == [1, 2]
            assert [e.type for e in stored] == ["run_started", "turn_end"]
            assert stored[1].payload["step"] == 2

    asyncio.run(scenario())


def test_a_queue_update_roundtrips() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresEventStore(database)
            await store.append([event(seq=1), event("queue_update", seq=2)])

            stored = await store.read_run("r1")

            assert stored[1].type == "queue_update"
            assert stored[1].payload == {
                "step": 1,
                "kind": "steering",
                "taken": 1,
                "pending": 0,
                "epoch": 1,
            }

    asyncio.run(scenario())


def test_the_same_event_is_stored_once() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresEventStore(database)
            one = event()

            # The id is chosen before the row exists, so a write that is
            # retried after a timeout must not duplicate it.
            await store.append([one])
            await store.append([one])

            assert len(await store.read_session("s1")) == 1

    asyncio.run(scenario())


def test_reads_follow_the_run_order_not_the_insert_order() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresEventStore(database)

            # 同一批里故意倒序：store 负责按 seq 排好再写。
            await store.append([event("turn_end", seq=2), event(seq=1)])

            stored = await store.read_run("r1")
            assert [item.seq for item in stored] == [1, 2]
            assert [item.ord for item in stored] == sorted(item.ord for item in stored)

    asyncio.run(scenario())


def test_session_reads_follow_the_database_insertion_order() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresEventStore(database)
            late = RunEvent(
                type="run_started",
                session_id="s1",
                run_id="r1",
                seq=1,
                payload=make_payload(),
                timestamp=datetime(2030, 1, 1, tzinfo=UTC),
            )
            early = RunEvent(
                type="run_started",
                session_id="s1",
                run_id="r2",
                seq=1,
                payload=make_payload(),
                timestamp=datetime(2020, 1, 1, tzinfo=UTC),
            )

            await store.append([late])
            await store.append([early])

            # created_at 是客户端时间，不能拿来排序；ord 才是插入顺序。
            assert [item.id for item in await store.read_session("s1")] == [
                late.id,
                early.id,
            ]

    asyncio.run(scenario())


def test_reads_can_page() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresEventStore(database)
            await store.append([event(seq=seq) for seq in range(1, 6)])

            assert [item.seq for item in await store.read_run("r1", after_seq=2)] == [
                3,
                4,
                5,
            ]
            assert [
                item.seq for item in await store.read_run("r1", after_seq=2, limit=2)
            ] == [3, 4]

            first = await store.read_session("s1", limit=2)
            rest = await store.read_session("s1", after_ord=first[-1].ord)
            assert [item.seq for item in first + rest] == [1, 2, 3, 4, 5]

    asyncio.run(scenario())


def test_an_invalid_event_rejects_the_whole_batch() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresEventStore(database)
            broken = RunEvent(
                type="turn_end",
                session_id="s1",
                run_id="r1",
                seq=2,
                payload={"step": 1},
            )

            with pytest.raises(InvalidEvent):
                await store.append([event(seq=1), broken])

            # 校验发生在事务之前，坏批次不会留下半条数据。
            assert await store.read_run("r1") == []

    asyncio.run(scenario())


def test_a_duplicate_seq_within_one_batch_is_refused() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresEventStore(database)
            with pytest.raises(InvalidEvent):
                await store.append([event(seq=1), event("turn_end", seq=1)])

    asyncio.run(scenario())


def run_event(run_id: str, kind: str, seq: int) -> RunEvent:
    return RunEvent(
        type=kind,
        session_id="s1",
        run_id=run_id,
        seq=seq,
        payload=make_payload(kind),
    )


def test_a_run_is_projected_from_its_events() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresEventStore(database)
            await store.append([event(seq=1), event("turn_end", seq=2)])

            running = await store.read_run_state("r1")
            assert running.status == "running"
            assert running.last_seq == 2
            assert running.finished_at is None

            await store.append([run_event("r1", "run_finished", 3)])

            done = await store.read_run_state("r1")
            assert done.status == "completed"
            assert done.last_seq == 3
            assert done.stop_reason == "completed"
            assert done.finished_at is not None

    asyncio.run(scenario())


def test_a_failed_run_records_the_error() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresEventStore(database)
            failed = RunEvent(
                type="run_failed",
                session_id="s1",
                run_id="r1",
                seq=2,
                payload=make_payload("run_failed", error_message="provider exploded"),
            )
            await store.append([event(seq=1), failed])

            state = await store.read_run_state("r1")
            assert state.status == "failed"
            assert state.error_message == "provider exploded"

    asyncio.run(scenario())


def test_a_late_batch_cannot_move_a_finished_run_backwards() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresEventStore(database)
            await store.append([event(seq=1), run_event("r1", "run_finished", 5)])
            # seq 3 从未写过，数据库允许写入；投影不能因此回到 running。
            await store.append([run_event("r1", "turn_end", 3)])

            state = await store.read_run_state("r1")
            assert state.status == "completed"
            assert state.last_seq == 5

    asyncio.run(scenario())


def test_runs_can_be_listed_by_session_and_status() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresEventStore(database)
            await store.append([event(seq=1), run_event("r1", "run_finished", 2)])
            await store.append([run_event("r2", "run_started", 1)])

            runs = await store.list_runs("s1")
            assert {run.id for run in runs} == {"r1", "r2"}

            completed = await store.list_runs("s1", status="completed")
            assert [run.id for run in completed] == ["r1"]

            assert await store.list_runs("nope") == []
            assert await store.read_run_state("nope") is None

            with pytest.raises(ValueError):
                await store.list_runs("s1", limit=0)

    asyncio.run(scenario())
