"""Steering and follow-up messages for one session, read from the store.

Nothing is kept in memory: a steer written in one process is seen by the run in
another at its next poll point. The queue is fenced by the lease epoch, so a
message written for one run is never handed to the next.

Every message also reports what became of it, so a sender that never saw it
arrive can find out why instead of guessing.
"""

from __future__ import annotations

from app.core.messages import Message, UserMessage
from app.store.input import InputKind, InputReason, InputStore, QueuedInput


class InputQueue:
    """The durable queue as one session sees it.

    One message is handed out per poll point. Draining all of them at once
    would let a burst skip the turn the user wanted to steer.
    """

    def __init__(self, inputs: InputStore, session_id: str) -> None:
        self._inputs = inputs
        self._session_id = session_id

    async def push(self, kind: InputKind, text: str) -> QueuedInput:
        return await self._inputs.push(self._session_id, kind, text)

    async def steer(self, text: str) -> QueuedInput:
        return await self.push("steering", text)

    async def follow_up(self, text: str) -> QueuedInput:
        return await self.push("follow_up", text)

    async def take_steering(self, *, epoch: int) -> list[Message]:
        return await self._take("steering", epoch=epoch)

    async def take_follow_up(self, *, epoch: int) -> list[Message]:
        return await self._take("follow_up", epoch=epoch)

    async def pending(self, *, epoch: int | None = None) -> list[QueuedInput]:
        return await self._inputs.pending(self._session_id, epoch=epoch)

    async def get(self, input_id: str) -> QueuedInput | None:
        """One message by the id `push` returned, whatever state it reached."""
        return await self._inputs.get(self._session_id, input_id)

    async def count(self, kind: InputKind, *, epoch: int) -> int:
        """How many messages of this kind are still waiting for this run."""
        waiting = await self._inputs.pending(self._session_id, epoch=epoch)
        return sum(1 for item in waiting if item.kind == kind)

    async def settle(self, *, epoch: int, reason: InputReason | None) -> int:
        """Close this run's messages; `reason` is None when the run finished."""
        return await self._inputs.settle(self._session_id, epoch=epoch, reason=reason)

    async def abandon(self, *, epoch: int) -> int:
        """Close what earlier epochs left open: this run cannot deliver it."""
        return await self._inputs.abandon(self._session_id, epoch=epoch)

    async def _take(self, kind: InputKind, *, epoch: int) -> list[Message]:
        queued = await self._inputs.take(self._session_id, kind, epoch=epoch)
        if queued is None:
            return []
        # The message keeps the time it was queued: it explains the order it
        # arrived in, which is not the order the run read it.
        return [UserMessage(content=queued.content, timestamp=queued.enqueued_at)]


__all__ = ["InputQueue"]
