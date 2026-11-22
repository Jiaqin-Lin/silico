from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.messages import Message, StopReason, Usage

from .types import CompactionReason, EventType, InvalidEvent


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


PAYLOADS: dict[EventType, type[Payload]] = {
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
    "run_finished": RunFinishedPayload,
    "run_failed": RunFailedPayload,
    "run_cancelled": RunCancelledPayload,
}


def validate_payload(event_type: EventType, payload: dict[str, Any]) -> dict[str, Any]:
    model = PAYLOADS.get(event_type)
    if model is None:
        raise InvalidEvent(f"unknown event type {event_type!r}")
    try:
        validated = model.model_validate(payload)
        return validated.model_dump(mode="json")
    except ValidationError as exc:
        raise InvalidEvent(f"{event_type} payload is invalid: {exc}") from exc
    except (TypeError, ValueError) as exc:
        raise InvalidEvent(
            f"{event_type} payload cannot be serialized: {exc}"
        ) from exc
