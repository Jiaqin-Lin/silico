from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from app.core.ids import new_id

EventType = Literal[
    "run_started",
    "turn_start",
    "message_start",
    "message_delta",
    "message_end",
    "tool_started",
    "tool_finished",
    "turn_end",
    "compaction_start",
    "compaction_end",
    "run_finished",
    "run_failed",
    "run_cancelled",
]

CompactionReason = Literal["manual", "threshold", "overflow"]

EventSubscription = EventType | Literal["*"]

RunStatus = Literal["running", "completed", "failed", "cancelled"]


class EventError(Exception):
    ...


class InvalidEvent(EventError, ValueError):
    ...


@dataclass(frozen=True, slots=True)
class Event:
    type: EventType
    session_id: str
    run_id: str
    seq: int
    payload: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=new_id)
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    ord: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", dict(self.payload))


@dataclass(frozen=True, slots=True)
class RunState:
    id: str
    session_id: str
    status: RunStatus
    last_seq: int
    started_at: datetime
    updated_at: datetime
    finished_at: datetime | None = None
    stop_reason: str | None = None
    error_message: str | None = None


EventHandler = Callable[[Event], Awaitable[None] | None]
