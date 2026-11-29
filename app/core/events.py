"""In-memory events emitted by the agent loop.

`AgentEvent` carries the full lifecycle of one run: agent, turn, streamed
message, and tool execution. It is never persisted and never carries entry ids;
`AgentSession` forwards the same events to the transcript and to each window.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .messages import AssistantMessage, Delta, Message, ToolResultMessage


class _Event(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AgentStart(_Event):
    type: Literal["agent_start"] = "agent_start"


class AgentEnd(_Event):
    type: Literal["agent_end"] = "agent_end"
    messages: list[Message] = Field(default_factory=list)


class TurnStart(_Event):
    type: Literal["turn_start"] = "turn_start"


class TurnEnd(_Event):
    type: Literal["turn_end"] = "turn_end"
    message: Message
    tool_results: list[ToolResultMessage] = Field(default_factory=list)


class MessageStart(_Event):
    type: Literal["message_start"] = "message_start"
    message: Message


class MessageUpdate(_Event):
    type: Literal["message_update"] = "message_update"
    message: AssistantMessage
    delta: Delta


class MessageEnd(_Event):
    type: Literal["message_end"] = "message_end"
    message: Message


class ToolExecutionStart(_Event):
    type: Literal["tool_execution_start"] = "tool_execution_start"
    tool_call_id: str
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolExecutionEnd(_Event):
    type: Literal["tool_execution_end"] = "tool_execution_end"
    tool_call_id: str
    tool_name: str
    content: str
    details: Any | None = None
    is_error: bool = False
    duration_ms: float = 0.0


AgentEvent = Annotated[
    AgentStart
    | AgentEnd
    | TurnStart
    | TurnEnd
    | MessageStart
    | MessageUpdate
    | MessageEnd
    | ToolExecutionStart
    | ToolExecutionEnd,
    Field(discriminator="type"),
]

AgentEventSink = Callable[[AgentEvent], Awaitable[None] | None]

__all__ = [
    "AgentEnd",
    "AgentEvent",
    "AgentEventSink",
    "AgentStart",
    "MessageEnd",
    "MessageStart",
    "MessageUpdate",
    "ToolExecutionEnd",
    "ToolExecutionStart",
    "TurnEnd",
    "TurnStart",
]
