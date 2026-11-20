from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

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

# Payloads carried in Event.data:
#   run_started:   agent, input
#   turn_start:    step
#   message_start: message (dict). For an assistant message this is an empty
#                  placeholder that message_delta events fill in.
#   message_delta: kind ("text" | "thinking"), delta (str)
#   message_end:   message (dict). This is the message to keep; message_start
#                  and the deltas exist for live rendering.
#   tool_started:  tool_call_id, tool_name, arguments
#   tool_finished: tool_call_id, tool_name, is_error, content, duration_ms
#   turn_end:      step, stop_reason
#   run_finished:  stop_reason, output, steps, usage, duration_ms
#   run_failed:    error_message, steps, duration_ms
#   run_cancelled: output, steps, usage, duration_ms
#
# Every event carries session_id and seq outside of data. A message_start with
# no matching message_end means the run stopped in the middle of that message.


@dataclass(slots=True)
class Event:
    """One record of what the agent did.

    `session_id` groups events into a conversation. `seq` orders them inside
    that conversation, starting at 1, so a consumer never has to sort by
    timestamp.
    """

    type: EventType
    session_id: str
    seq: int
    data: dict[str, Any] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "session_id": self.session_id,
            "seq": self.seq,
            **self.data,
            "timestamp": self.timestamp.isoformat(),
        }


EventHandler = Callable[[Event], Awaitable[None] | None]
