"""Steering and follow-up messages for the run currently in progress.

The queue lives in this process only: one desktop process owns every window, so
there is nothing to persist and nothing to coordinate. Every queued message
carries the token of the run that may deliver it; a run that ends leaves its
unread messages marked `unanswered / run_ended` instead of feeding them to the
next one.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal

from app.core.clock import SYSTEM_CLOCK, Clock
from app.core.ids import DEFAULT_IDS, IdSource
from app.core.messages import Message, UserMessage

InputKind = Literal["steering", "follow_up"]
InputStatus = Literal["queued", "placed", "done", "unanswered"]
InputReason = Literal["aborted", "max_steps", "error", "run_ended"]


class NotRunning(Exception):
    """No run is open, so there is nothing to steer."""


class UnknownInput(Exception):
    """The id was never queued in this process, or the process restarted."""


@dataclass(frozen=True, slots=True)
class QueuedInput:
    """One message and what became of it, by the id `steer` returned."""

    id: str
    kind: InputKind
    content: str
    enqueued_at: datetime
    token: int
    status: InputStatus = "queued"
    taken_at: datetime | None = None
    reason: InputReason | None = None
    settled_at: datetime | None = None


class InputQueue:
    """The messages waiting for one session's current run, in arrival order."""

    def __init__(
        self, *, clock: Clock = SYSTEM_CLOCK, ids: IdSource = DEFAULT_IDS
    ) -> None:
        self._clock = clock
        self._ids = ids
        self._waiting: deque[QueuedInput] = deque()
        self._history: list[QueuedInput] = []
        self._token: int | None = None
        self._next_token = 0

    @property
    def token(self) -> int | None:
        """The run that may read the queue right now, if any."""
        return self._token

    def start_run(self) -> int:
        """Open a new run; messages from earlier runs can no longer be read."""
        self._next_token += 1
        self._token = self._next_token
        return self._token

    def finish_run(self, reason: InputReason | None) -> None:
        """Close this run: delivered messages are done, the rest say why not."""
        token = self._token
        if token is None:
            return
        closed = reason or "run_ended"
        while self._waiting:
            item = self._waiting.popleft()
            self._history.append(
                replace(
                    item,
                    status="unanswered",
                    reason=closed,
                    settled_at=self._clock.now(),
                )
            )
        for index, item in enumerate(self._history):
            if item.token != token or item.status != "placed":
                continue
            answered = reason is None
            self._history[index] = replace(
                item,
                status="done" if answered else "unanswered",
                reason=None if answered else closed,
                settled_at=self._clock.now(),
            )
        self._token = None

    def push(self, kind: InputKind, content: str) -> QueuedInput:
        """Queue one message for the current run; refuses when idle."""
        if self._token is None:
            raise NotRunning("this session is not running")
        queued = QueuedInput(
            id=self._ids.new_id(),
            kind=kind,
            content=content,
            enqueued_at=self._clock.now(),
            token=self._token,
        )
        self._waiting.append(queued)
        return queued

    def take_steering(self) -> list[Message]:
        """Hand out one steering message, keeping the rest for the next turn."""
        return self._take("steering")

    def take_follow_up(self) -> list[Message]:
        """Hand out one follow-up message once the agent would stop."""
        return self._take("follow_up")

    def count(self, kind: InputKind) -> int:
        """How many messages of this kind are still waiting for this run."""
        return sum(
            1
            for item in self._waiting
            if item.token == self._token and item.kind == kind
        )

    def pending(self, kind: InputKind | None = None) -> list[QueuedInput]:
        """The messages a later poll of this run would still take."""
        return [item for item in self._waiting if kind is None or item.kind == kind]

    def get(self, input_id: str) -> QueuedInput | None:
        """One message by the id `push` returned, whatever state it reached."""
        for item in (*self._history, *self._waiting):
            if item.id == input_id:
                return item
        return None

    def _take(self, kind: InputKind) -> list[Message]:
        token = self._token
        if token is None:
            raise NotRunning("this session is not running")
        for item in self._waiting:
            if item.token != token or item.kind != kind:
                continue
            self._waiting.remove(item)
            taken = replace(item, status="placed", taken_at=self._clock.now())
            self._history.append(taken)
            # The message keeps the time it was queued: that explains the order
            # it arrived in, which is not the order the run read it.
            return [UserMessage(content=taken.content, timestamp=taken.enqueued_at)]
        return []


__all__ = [
    "InputKind",
    "InputQueue",
    "InputReason",
    "InputStatus",
    "NotRunning",
    "QueuedInput",
    "UnknownInput",
]
