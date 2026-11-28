"""The durable audit event, its payloads, and the store contract.

`RunEvent` is what survives a run. Streaming `AgentEvent`s stay in memory and
never reach this module; `agent/audit.py` translates one to the other.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.ids import new_id
from app.core.messages import Message, StopReason, Usage

RunEventType = Literal[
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
    "queue_update",
    "run_finished",
    "run_failed",
    "run_cancelled",
]

CompactionReason = Literal["manual", "threshold", "overflow"]

RunEventSubscription = RunEventType | Literal["*"]

RunStatus = Literal["running", "completed", "failed", "cancelled"]


class EventError(Exception): ...


class InvalidEvent(EventError, ValueError): ...


@dataclass(frozen=True, slots=True)
class RunEvent:
    type: RunEventType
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


RunEventHandler = Callable[[RunEvent], Awaitable[None] | None]


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RunRequest(Payload):
    model: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    tools: list[str] = Field(default_factory=list)
    system_prompt: str


class RunStartedPayload(Payload):
    agent: str
    input: str
    request: RunRequest
    current_entry_id: str | None = None


class TurnStartPayload(Payload):
    step: int = Field(ge=0)


class MessageStartPayload(Payload):
    step: int = Field(ge=0)
    message_id: str
    message: Message


class MessageDeltaPayload(Payload):
    step: int = Field(ge=0)
    message_id: str
    kind: Literal["text", "thinking"]
    delta: str


class MessageEndPayload(Payload):
    step: int = Field(ge=0)
    message_id: str
    message: Message


class ToolStartedPayload(Payload):
    step: int = Field(ge=0)
    tool_call_id: str
    tool_name: str
    arguments: dict[str, Any]


class ToolFinishedPayload(Payload):
    step: int = Field(ge=0)
    tool_call_id: str
    tool_name: str
    message_id: str
    is_error: bool
    content: str
    duration_ms: float


class TurnEndPayload(Payload):
    step: int = Field(ge=0)
    stop_reason: StopReason


class CompactionStartPayload(Payload):
    step: int = Field(ge=0)
    reason: CompactionReason


class CompactionEndPayload(Payload):
    step: int = Field(ge=0)
    reason: CompactionReason
    tokens_before: int = Field(ge=0)
    tokens_after: int | None = Field(default=None, ge=0)
    will_retry: bool = False
    error_message: str | None = None


class QueueUpdatePayload(Payload):
    step: int = Field(ge=0)
    kind: Literal["steering", "follow_up"]
    taken: int = Field(ge=0)
    pending: int = Field(ge=0)
    epoch: int = Field(ge=1)


class RunFinishedPayload(Payload):
    stop_reason: Literal["completed", "max_steps"]
    output: str
    steps: int = Field(ge=0)
    usage: Usage
    duration_ms: float


class RunFailedPayload(Payload):
    error_message: str
    error: dict[str, Any] | None = None
    steps: int = Field(ge=0)
    duration_ms: float


class RunCancelledPayload(Payload):
    stop_reason: Literal["aborted"]
    output: str
    steps: int = Field(ge=0)
    usage: Usage
    duration_ms: float


PAYLOADS: dict[RunEventType, type[Payload]] = {
    "run_started": RunStartedPayload,
    "turn_start": TurnStartPayload,
    "message_start": MessageStartPayload,
    "message_delta": MessageDeltaPayload,
    "message_end": MessageEndPayload,
    "tool_started": ToolStartedPayload,
    "tool_finished": ToolFinishedPayload,
    "turn_end": TurnEndPayload,
    "compaction_start": CompactionStartPayload,
    "compaction_end": CompactionEndPayload,
    "queue_update": QueueUpdatePayload,
    "run_finished": RunFinishedPayload,
    "run_failed": RunFailedPayload,
    "run_cancelled": RunCancelledPayload,
}


def validate_payload(
    event_type: RunEventType, payload: dict[str, Any]
) -> dict[str, Any]:
    model = PAYLOADS.get(event_type)
    if model is None:
        raise InvalidEvent(f"unknown event type {event_type!r}")
    try:
        validated = model.model_validate(payload)
        return validated.model_dump(mode="json")
    except ValidationError as exc:
        raise InvalidEvent(f"{event_type} payload is invalid: {exc}") from exc
    except (TypeError, ValueError) as exc:
        raise InvalidEvent(f"{event_type} payload cannot be serialized: {exc}") from exc


class EventStore(Protocol):
    async def append(self, events: Sequence[RunEvent]) -> None: ...

    async def read_run(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        limit: int | None = None,
    ) -> list[RunEvent]: ...

    async def read_session(
        self,
        session_id: str,
        *,
        after_ord: int = 0,
        limit: int | None = None,
    ) -> list[RunEvent]: ...

    async def read_run_state(self, run_id: str) -> RunState | None: ...

    async def list_runs(
        self,
        session_id: str,
        *,
        status: RunStatus | None = None,
        limit: int = 50,
    ) -> list[RunState]: ...

    async def list_running(self) -> list[RunState]:
        """Every run the store still calls running, oldest first."""
        ...
