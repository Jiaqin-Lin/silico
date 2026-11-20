from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

StopReason = Literal["stop", "length", "tool_use", "error", "aborted"]


def _now() -> datetime:
    return datetime.now(UTC)


class Usage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float | None = None
    estimated: bool = False

    def __add__(self, other: Usage) -> Usage:
        if self.cost_usd is None and other.cost_usd is None:
            cost_usd = None
        else:
            cost_usd = (self.cost_usd or 0.0) + (other.cost_usd or 0.0)
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
            cost_usd=cost_usd,
            estimated=self.estimated or other.estimated,
        )


class TextContent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["text"] = "text"
    text: str


class ThinkingContent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["thinking"] = "thinking"
    thinking: str = ""


class ToolCallContent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["toolCall"] = "toolCall"
    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    arguments_error: str | None = None


AssistantContent = Annotated[
    TextContent | ThinkingContent | ToolCallContent,
    Field(discriminator="type"),
]


class Delta(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["text", "thinking"]
    text: str


class ModelError(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    type: str = "Exception"
    message: str = ""
    provider: str | None = None
    status_code: int | None = None
    body: str | None = None


class SystemMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Literal["system"] = "system"
    content: str


class UserMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Literal["user"] = "user"
    content: str
    timestamp: datetime = Field(default_factory=_now)


class AssistantMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Literal["assistant"] = "assistant"
    content: list[AssistantContent] = Field(default_factory=list)
    model: str = ""
    usage: Usage = Field(default_factory=Usage)
    stop_reason: StopReason = "stop"
    error_message: str | None = None
    error: ModelError | None = None
    duration_ms: float | None = None
    timestamp: datetime = Field(default_factory=_now)

    @property
    def text(self) -> str:
        return "".join(
            block.text for block in self.content if isinstance(block, TextContent)
        )

    @property
    def thinking(self) -> str:
        return "".join(
            block.thinking
            for block in self.content
            if isinstance(block, ThinkingContent)
        )

    @property
    def tool_calls(self) -> list[ToolCallContent]:
        return [block for block in self.content if isinstance(block, ToolCallContent)]


class ToolResultMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Literal["toolResult"] = "toolResult"
    tool_call_id: str
    tool_name: str
    content: str
    is_error: bool = False
    details: Any | None = None
    duration_ms: float = 0.0
    timestamp: datetime = Field(default_factory=_now)


Message = Annotated[
    SystemMessage | UserMessage | AssistantMessage | ToolResultMessage,
    Field(discriminator="role"),
]


def is_aborted(message: Message) -> bool:
    return isinstance(message, AssistantMessage) and message.stop_reason == "aborted"


_message_adapter: TypeAdapter[Any] = TypeAdapter(Message)


def message_to_dict(message: Message) -> dict[str, Any]:
    return message.model_dump(mode="json")


def message_from_dict(payload: Mapping[str, Any]) -> Message:
    return _message_adapter.validate_python(dict(payload))
