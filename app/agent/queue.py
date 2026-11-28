"""Steering and follow-up messages for one session, read from the store.

Nothing is kept in memory: a steer written in one process is seen by the run in
another at its next poll point. The queue is fenced by the lease epoch, so a
message written for one run is never handed to the next.
"""

from __future__ import annotations

from app.core.messages import Message, UserMessage
from app.store.input import InputKind, InputStore, QueuedInput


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

    async def count(self, kind: InputKind, *, epoch: int) -> int:
        """How many messages of this kind are still waiting for this run."""
        waiting = await self._inputs.pending(self._session_id, epoch=epoch)
        return sum(1 for item in waiting if item.kind == kind)

    async def clear(self, *, epoch: int) -> int:
        return await self._inputs.clear(self._session_id, epoch=epoch)

    async def _take(self, kind: InputKind, *, epoch: int) -> list[Message]:
        queued = await self._inputs.take(self._session_id, kind, epoch=epoch)
        if queued is None:
            return []
        # The message keeps the time it was queued: it explains the order it
        # arrived in, which is not the order the run read it.
        return [UserMessage(content=queued.content, timestamp=queued.enqueued_at)]


__all__ = ["InputQueue"]
