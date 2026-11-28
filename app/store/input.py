"""The durable steering and follow-up queue.

A queued message belongs to the run that held the session when it was written:
it carries that lease's epoch and is only handed to that holder. A run that
dies therefore leaves nothing behind for the next run to pick up by mistake.

Writing to the queue needs no local run. It needs a live lease on the session,
which is how another process knows a run exists to steer.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

InputKind = Literal["steering", "follow_up"]


@dataclass(frozen=True, slots=True)
class QueuedInput:
    id: str
    session_id: str
    kind: InputKind
    epoch: int
    content: str
    enqueued_at: datetime
    taken_at: datetime | None = None


class InputStore(Protocol):
    async def push(self, session_id: str, kind: InputKind, content: str) -> QueuedInput:
        """Queue one message for the running epoch, or raise `LeaseLost`."""
        ...

    async def take(
        self, session_id: str, kind: InputKind, *, epoch: int
    ) -> QueuedInput | None:
        """Claim the oldest untaken message of this epoch, if there is one."""
        ...

    async def pending(
        self, session_id: str, *, epoch: int | None = None
    ) -> list[QueuedInput]:
        """Messages still waiting, oldest first; no one is claiming them."""
        ...

    async def clear(self, session_id: str, *, epoch: int) -> int:
        """Drop what this epoch never delivered; a finished run leaves no queue."""
        ...


__all__ = ["InputKind", "InputStore", "QueuedInput"]
