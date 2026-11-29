"""The queue one session reads: one message per poll, stamped when it was sent."""

from __future__ import annotations

import asyncio

from app.agent.queue import InputQueue
from tests.fakes import FixedClock, InMemorySessionStore


async def running(store: InMemorySessionStore) -> int:
    await store.ensure("s1", agent="tester")
    lease = await store.leases.acquire("s1", holder="host-a", ttl_s=60)
    return lease.epoch


def test_a_poll_hands_out_one_message_with_the_time_it_was_queued() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore(clock=FixedClock())
        epoch = await running(store)
        queue = InputQueue(store.inputs, "s1")

        queued = await queue.steer("change of plan")
        messages = await queue.take_steering(epoch=epoch)

        assert [message.content for message in messages] == ["change of plan"]
        assert messages[0].timestamp == queued.enqueued_at
        assert await queue.take_steering(epoch=epoch) == []

    asyncio.run(scenario())


def test_a_follow_up_is_kept_apart_from_a_steer() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        epoch = await running(store)
        queue = InputQueue(store.inputs, "s1")

        await queue.steer("now")
        await queue.follow_up("afterwards")

        assert [item.content for item in await queue.take_follow_up(epoch=epoch)] == [
            "afterwards"
        ]
        assert [item.content for item in await queue.take_steering(epoch=epoch)] == [
            "now"
        ]

    asyncio.run(scenario())


def test_pending_shows_what_a_later_poll_would_take() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        epoch = await running(store)
        queue = InputQueue(store.inputs, "s1")
        await queue.steer("first")
        await queue.steer("second")

        assert [item.content for item in await queue.pending()] == ["first", "second"]

        await queue.settle(epoch=epoch, reason=None)
        assert await queue.pending() == []

    asyncio.run(scenario())


def test_a_queue_for_another_epoch_reads_nothing() -> None:
    async def scenario() -> None:
        store = InMemorySessionStore()
        epoch = await running(store)
        queue = InputQueue(store.inputs, "s1")
        await queue.steer("for this run")

        assert await queue.take_steering(epoch=epoch + 1) == []

    asyncio.run(scenario())
