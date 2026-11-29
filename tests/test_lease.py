"""Leases: one live holder per session, and a fence on every write.

The same rules run against the in-memory doubles and the Postgres tables.
Expiry is moved forward by hand: the in-memory clock is advanced, the Postgres
row is backdated, both call the same scene.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from app.core.messages import UserMessage
from app.store import (
    Lease,
    LeaseBusy,
    LeasedSessionStore,
    LeaseLost,
    LeaseStore,
    SessionStore,
    UnknownSession,
)
from app.store.lease_postgres import PostgresLeaseStore
from app.store.session_postgres import PostgresSessionStore
from tests.fakes import FixedClock, InMemorySessionStore, entries
from tests.pg import postgres

Expire = Callable[[str], Awaitable[None]]
Scene = Callable[[LeaseStore, SessionStore, Expire], Awaitable[None]]


def run(backend: str, scene: Scene) -> None:
    async def execute() -> None:
        if backend == "memory":
            clock = FixedClock()
            store = InMemorySessionStore(clock=clock)

            async def expire(session_id: str) -> None:
                clock.advance(3600)

            await scene(store.leases, store, expire)
            return

        async with postgres() as database:
            leases = PostgresLeaseStore(database)
            store = PostgresSessionStore(database)

            async def expire(session_id: str) -> None:
                async with database.transaction() as tx:
                    await tx.execute(
                        "update session_lease set expires_at = now() "
                        "- interval '1 second' where session_id = %s",
                        (session_id,),
                    )

            await scene(leases, store, expire)

    asyncio.run(execute())


async def start(store: SessionStore) -> None:
    await store.ensure("s1", agent="tester")


def strip(lease: Lease) -> Lease:
    """Drop the expiry, which each backend moves differently."""
    return Lease(
        session_id=lease.session_id,
        holder=lease.holder,
        epoch=lease.epoch,
        expires_at=lease.expires_at,
    )


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_a_second_holder_is_refused_while_the_lease_is_live(backend: str) -> None:
    async def scene(leases: LeaseStore, store: SessionStore, expire: Expire) -> None:
        await start(store)
        await leases.acquire("s1", holder="host-a", ttl_s=60)

        with pytest.raises(LeaseBusy, match="s1"):
            await leases.acquire("s1", holder="host-b", ttl_s=60)

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_an_expired_lease_is_taken_over_with_a_new_epoch(backend: str) -> None:
    async def scene(leases: LeaseStore, store: SessionStore, expire: Expire) -> None:
        await start(store)
        first = await leases.acquire("s1", holder="host-a", ttl_s=1)
        await expire("s1")

        second = await leases.acquire("s1", holder="host-b", ttl_s=60)

        assert second.epoch == first.epoch + 1
        assert second.holder == "host-b"
        assert await leases.holds(first) is False
        assert await leases.holds(second) is True

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_a_write_from_an_expired_holder_is_refused(backend: str) -> None:
    async def scene(leases: LeaseStore, store: SessionStore, expire: Expire) -> None:
        await start(store)
        old = await leases.acquire("s1", holder="host-a", ttl_s=1)
        old_view = LeasedSessionStore(store, old)
        await old_view.append("s1", entries(UserMessage(content="before"), ids=["u1"]))

        await expire("s1")
        new = await leases.acquire("s1", holder="host-b", ttl_s=60)

        # The epoch turned over, so the old holder may not write any more.
        with pytest.raises(LeaseLost):
            await old_view.append(
                "s1", entries(UserMessage(content="stale"), ids=["u2"])
            )
        with pytest.raises(LeaseLost):
            await old_view.move_to("s1", None)
        with pytest.raises(LeaseLost):
            await old_view.set_model("s1", "other-model")

        new_view = LeasedSessionStore(store, new)
        await new_view.append("s1", entries(UserMessage(content="fresh"), ids=["u3"]))
        assert [entry.id for entry in await store.path("s1")] == ["u1", "u3"]

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_renewing_pushes_the_expiry_out(backend: str) -> None:
    async def scene(leases: LeaseStore, store: SessionStore, expire: Expire) -> None:
        await start(store)
        lease = await leases.acquire("s1", holder="host-a", ttl_s=60)

        renewed = await leases.renew(lease, ttl_s=120)

        assert renewed.epoch == lease.epoch
        assert renewed.expires_at > lease.expires_at
        assert await leases.holds(lease) is True

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_renewing_a_lost_lease_fails(backend: str) -> None:
    async def scene(leases: LeaseStore, store: SessionStore, expire: Expire) -> None:
        await start(store)
        lease = await leases.acquire("s1", holder="host-a", ttl_s=1)
        await expire("s1")

        with pytest.raises(LeaseLost):
            await leases.renew(lease, ttl_s=60)

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_releasing_makes_the_session_available_without_resetting_the_epoch(
    backend: str,
) -> None:
    async def scene(leases: LeaseStore, store: SessionStore, expire: Expire) -> None:
        await start(store)
        first = await leases.acquire("s1", holder="host-a", ttl_s=600)

        await leases.release(first)

        assert await leases.holds(first) is False
        second = await leases.acquire("s1", holder="host-b", ttl_s=60)
        assert second.epoch == first.epoch + 1

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_releasing_a_lost_lease_changes_nothing(backend: str) -> None:
    async def scene(leases: LeaseStore, store: SessionStore, expire: Expire) -> None:
        await start(store)
        old = await leases.acquire("s1", holder="host-a", ttl_s=1)
        await expire("s1")
        new = await leases.acquire("s1", holder="host-b", ttl_s=60)

        await leases.release(old)

        assert await leases.holds(new) is True

    run(backend, scene)


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_a_lease_is_bound_to_one_session_at_a_time(backend: str) -> None:
    async def scene(leases: LeaseStore, store: SessionStore, expire: Expire) -> None:
        await store.ensure("s1", agent="tester")
        await store.ensure("s2", agent="tester")

        first = await leases.acquire("s1", holder="host-a", ttl_s=60)
        second = await leases.acquire("s2", holder="host-a", ttl_s=60)

        assert (first.session_id, second.session_id) == ("s1", "s2")
        assert strip(first).epoch == strip(second).epoch == 1

    run(backend, scene)


@pytest.mark.parametrize("backend", ["postgres"])
def test_a_lease_needs_a_session(backend: str) -> None:
    async def scene(leases: LeaseStore, store: SessionStore, expire: Expire) -> None:
        with pytest.raises(UnknownSession):
            await leases.acquire("missing", holder="host-a", ttl_s=60)

    run(backend, scene)


def test_two_connections_racing_for_one_session_leave_one_winner() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            store = PostgresSessionStore(database)
            await start(store)
            hosts = [PostgresLeaseStore(database) for _ in range(2)]

            async def take(index: int) -> Lease:
                return await hosts[index].acquire(
                    "s1", holder=f"host-{index}", ttl_s=60
                )

            results = await asyncio.gather(take(0), take(1), return_exceptions=True)

            won = [item for item in results if isinstance(item, Lease)]
            refused = [item for item in results if isinstance(item, LeaseBusy)]
            assert len(won) == 1
            assert len(refused) == 1
            assert await hosts[0].holds(won[0]) is True

    asyncio.run(scenario())
