"""The durable input queue: fenced pushes, one claim per poll, per-epoch reads.

The Postgres scenes skip without a reachable database. The cross-process case
opens two connections on purpose: it is the property that matters, not the
function call.
"""

from __future__ import annotations

import asyncio

import pytest

from app.agent.session import AgentSession
from app.core.messages import TextContent
from app.store import LeaseLost
from app.store.db import Database
from app.store.input_postgres import PostgresInputStore
from app.store.lease_postgres import PostgresLeaseStore
from app.store.session_postgres import PostgresSessionStore
from tests.fakes import (
    FixedClock,
    GatedLLM,
    InMemorySessionStore,
    assistant,
    make_bus,
    make_config,
    make_registry,
)
from tests.pg import TEST_DSN, postgres, postgres_session


def run(backend: str, scene) -> None:  # type: ignore[no-untyped-def]
    async def execute() -> None:
        if backend == "memory":
            clock = FixedClock()
            store = InMemorySessionStore(clock=clock)

            async def expire() -> None:
                clock.advance(3600)

            await scene(store.inputs, store.leases, store, expire)
            return

        async with postgres() as database:
            store = PostgresSessionStore(database)
            inputs = PostgresInputStore(database)
            leases = PostgresLeaseStore(database)

            async def expire() -> None:
                async with database.transaction() as tx:
                    await tx.execute(
                        "update session_lease set expires_at = now() "
                        "- interval '1 second'"
                    )

            await scene(inputs, leases, store, expire)

    asyncio.run(execute())


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_a_message_needs_a_live_run(backend: str) -> None:
    async def scene(inputs, leases, store, expire) -> None:
        await store.ensure("s1", agent="tester")

        with pytest.raises(LeaseLost, match="no live run"):
            await inputs.push("s1", "steering", "hi")

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_one_message_is_claimed_per_poll_in_order(backend: str) -> None:
    async def scene(inputs, leases, store, expire) -> None:
        await store.ensure("s1", agent="tester")
        lease = await leases.acquire("s1", holder="host-a", ttl_s=60)
        await inputs.push("s1", "steering", "first")
        await inputs.push("s1", "steering", "second")
        await inputs.push("s1", "follow_up", "later")

        first = await inputs.take("s1", "steering", epoch=lease.epoch)
        second = await inputs.take("s1", "steering", epoch=lease.epoch)
        third = await inputs.take("s1", "steering", epoch=lease.epoch)
        follow_up = await inputs.take("s1", "follow_up", epoch=lease.epoch)

        assert first is not None and first.content == "first"
        assert second is not None and second.content == "second"
        assert third is None
        assert follow_up is not None and follow_up.content == "later"
        assert first.taken_at is not None

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_pending_lists_what_nobody_claimed(backend: str) -> None:
    async def scene(inputs, leases, store, expire) -> None:
        await store.ensure("s1", agent="tester")
        lease = await leases.acquire("s1", holder="host-a", ttl_s=60)
        await inputs.push("s1", "steering", "first")
        await inputs.push("s1", "steering", "second")
        await inputs.take("s1", "steering", epoch=lease.epoch)

        assert [item.content for item in await inputs.pending("s1")] == ["second"]

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_a_message_written_for_one_run_is_not_handed_to_the_next(backend: str) -> None:
    async def scene(inputs, leases, store, expire) -> None:
        await store.ensure("s1", agent="tester")
        first = await leases.acquire("s1", holder="host-a", ttl_s=1)
        await inputs.push("s1", "steering", "for the first run")

        await expire()
        second = await leases.acquire("s1", holder="host-b", ttl_s=60)

        assert second.epoch == first.epoch + 1
        assert await inputs.take("s1", "steering", epoch=second.epoch) is None

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_clear_drops_only_the_undelivered_messages_of_that_run(backend: str) -> None:
    async def scene(inputs, leases, store, expire) -> None:
        await store.ensure("s1", agent="tester")
        lease = await leases.acquire("s1", holder="host-a", ttl_s=60)
        await inputs.push("s1", "steering", "delivered")
        await inputs.push("s1", "steering", "never delivered")
        await inputs.take("s1", "steering", epoch=lease.epoch)

        dropped = await inputs.clear("s1", epoch=lease.epoch)

        assert dropped == 1
        assert await inputs.pending("s1") == []

    run(backend, scene)


def test_a_steer_from_another_process_arrives_at_the_next_poll() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresSessionStore(database)
            started = asyncio.Event()
            release = asyncio.Event()
            llm = GatedLLM(
                [
                    assistant(TextContent(text="first")),
                    assistant(TextContent(text="second")),
                ],
                started,
                release,
            )
            runner = postgres_session(
                database, store, llm, tools=make_registry([]), events=make_bus([])
            )
            run = asyncio.create_task(
                runner.say(session_id="s1", text="go", config=make_config(tools=()))
            )
            await started.wait()

            # A second pool is what another process sees: no shared memory,
            # only the rows.
            other = await Database.open(TEST_DSN)
            try:
                steerer = AgentSession(
                    store=PostgresSessionStore(other),
                    leases=PostgresLeaseStore(other),
                    inputs=PostgresInputStore(other),
                    stream_fn=llm,
                    tools=make_registry([]),
                    events=make_bus([]),
                )
                await steerer.steer("s1", "change of plan")
            finally:
                await other.close()
            release.set()

            result = await run

            assert result.output == "second"
            assert result.steps == 2
            assert llm.requests[1]["messages"][-1].content == "change of plan"
            entries = await store.path("s1")
            asked = [entry.message.content for entry in entries if entry.kind == "user"]
            assert asked == ["go", "change of plan"]

    asyncio.run(scenario())
