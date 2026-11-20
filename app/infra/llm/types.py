"""Messages exchanged with the model, in a format the app owns.

LiteLLM/OpenAI shapes only exist at the client boundary (`convert.py`).
Everything else, including the agent loop and the store, uses these types.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

StopReason = Literal["stop", "length", "tool_use", "error"]


def _now() -> datetime:
    return datetime.now(UTC)


class Usage(BaseModel):
    """Token counts and cost for one request.

    `input_tokens` excludes cached tokens; `total_tokens` is the sum of all
    four counts. This matches how pi reports usage.

    `estimated` is True when the provider reported nothing and the counts were
    measured from the text instead. Read the numbers, but do not bill on them.
    """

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
    """What the model reasoned before answering."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["thinking"] = "thinking"
    thinking: str = ""


class ToolCallContent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["toolCall"] = "toolCall"
    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    # Set when the provider sent arguments that are not a JSON object. The
    # agent loop turns this into an error tool result so the model can retry.
    arguments_error: str | None = None


AssistantContent = Annotated[
    TextContent | ThinkingContent | ToolCallContent,
    Field(discriminator="type"),
]


class Delta(BaseModel):
    """One piece of a message, emitted while it streams."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["text", "thinking"]
    text: str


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
    # Mirrors `ToolResult`: content for the model, the rest for logs/UI.
    content: str
    is_error: bool = False
    # Raw tool value for logs/UI. JSON-safe; never sent to the model.
    details: Any | None = None
    duration_ms: float = 0.0
    timestamp: datetime = Field(default_factory=_now)


Message = Annotated[
    SystemMessage | UserMessage | AssistantMessage | ToolResultMessage,
    Field(discriminator="role"),
]
