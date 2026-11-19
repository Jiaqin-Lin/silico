from typing import Literal, Any
from dataclasses import dataclass, field
from datetime import datetime, UTC
from typing import Callable
from collections.abc import Awaitable
import logging

logger = logging.getLogger(__name__)

EventType = Literal[
    "run_started",
    "llm_started",
    "llm_response",
    "tool_started",
    "tool_finished",
    "workflow_node_started",
    "workflow_node_finished",
    "run_interrupted",
    "run_resumed",
    "run_finished",
    "run_failed",
    "run_cancelled",
]

EventSubscription = EventType | Literal["*"]

@dataclass(slots=True)
class Event:

    type: EventType
    run_id: str
    data: dict[str, Any] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "run_id": self.run_id,
            **self.data,
            "timestamp": self.timestamp.isoformat(),
        }

EventHandler = Callable[[Event], Awaitable[None] | None]