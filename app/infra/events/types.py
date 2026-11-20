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
    "run_finished",
    "run_failed",
    "run_cancelled",
]

EventSubscription = EventType | Literal["*"]


@dataclass(slots=True)
class Event:
    type: EventType
    session_id: str
    run_id: str
    seq: int
    data: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=new_id)
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "session_id": self.session_id,
            "run_id": self.run_id,
            "seq": self.seq,
            "data": self.data,
            "timestamp": self.timestamp.isoformat(),
        }


EventHandler = Callable[[Event], Awaitable[None] | None]
