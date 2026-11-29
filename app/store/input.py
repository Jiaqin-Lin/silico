"""The durable steering and follow-up queue.

A queued message belongs to the run that held the session when it was written:
it carries that lease's epoch and is only handed to that holder. A run that
dies therefore leaves nothing behind for the next run to pick up by mistake.

Writing to the queue needs no local run. It needs a live lease on the session,
which is how another process knows a run exists to steer.

Every row also keeps what became of it, so the sender never has to guess:
`queued` waits, `placed` went into a turn, `done` was answered, and
`unanswered` was closed with a reason instead.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

InputKind = Literal["steering", "follow_up"]

InputStatus = Literal["queued", "placed", "done", "unanswered"]

# Why a message was never answered: the run hit its step limit, the model
# failed, the run was cancelled or taken over, or it simply ended first.
InputReason = Literal["max_steps", "error", "aborted", "run_ended"]


@dataclass(frozen=True, slots=True)
class QueuedInput:
    id: str
    session_id: str
    kind: InputKind
    epoch: int
    content: str
    enqueued_at: datetime
    taken_at: datetime | None = None
    status: InputStatus = "queued"
    reason: InputReason | None = None
    settled_at: datetime | None = None


class InputStore(Protocol):
    async def push(self, session_id: str, kind: InputKind, content: str) -> QueuedInput:
        """Queue one message for the running epoch, or raise `LeaseLost`."""
        ...

    async def take(
        self, session_id: str, kind: InputKind, *, epoch: int
    ) -> QueuedInput | None:
        """Claim the oldest waiting message of this epoch, if there is one."""
        ...

    async def pending(
        self, session_id: str, *, epoch: int | None = None
    ) -> list[QueuedInput]:
        """Messages still waiting, oldest first; no one is claiming them."""
        ...

    async def get(self, session_id: str, input_id: str) -> QueuedInput | None:
        """One message by the id `push` returned, whatever state it reached."""
        ...

    async def settle(
        self, session_id: str, *, epoch: int, reason: InputReason | None
    ) -> int:
        """Close this epoch's open messages; `reason` is None when the run finished."""
        ...

    async def abandon(self, session_id: str, *, epoch: int) -> int:
        """Close what earlier epochs left open: no later run can deliver it."""
        ...


__all__ = [
    "InputKind",
    "InputReason",
    "InputStatus",
    "InputStore",
    "QueuedInput",
]
