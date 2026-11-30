from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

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


class ImageContent(BaseModel):
    """One inline image: base64 payload plus the type the provider should see."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["image"] = "image"
    data: str = Field(min_length=1)
    mime_type: str = Field(min_length=1)

    @field_validator("mime_type")
    @classmethod
    def _mime_type_is_an_image(cls, value: str) -> str:
        if not value.startswith("image/"):
            raise ValueError(f"mime_type must start with 'image/': {value!r}")
        return value


ContentBlock = Annotated[TextContent | ImageContent, Field(discriminator="type")]
Content = str | list[ContentBlock]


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
    content: Content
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
    content: Content
    is_error: bool = False
    details: Any | None = None
    duration_ms: float = 0.0
    timestamp: datetime = Field(default_factory=_now)


class CompactionSummaryMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Literal["compactionSummary"] = "compactionSummary"
    summary: str
    tokens_before: int
    first_kept_entry_id: str
    read_files: list[str] = Field(default_factory=list)
    modified_files: list[str] = Field(default_factory=list)
    timestamp: datetime = Field(default_factory=_now)


class BranchSummaryMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Literal["branchSummary"] = "branchSummary"
    summary: str
    from_id: str | None = None
    read_files: list[str] = Field(default_factory=list)
    modified_files: list[str] = Field(default_factory=list)
    timestamp: datetime = Field(default_factory=_now)


Message = Annotated[
    SystemMessage
    | UserMessage
    | AssistantMessage
    | ToolResultMessage
    | CompactionSummaryMessage
    | BranchSummaryMessage,
    Field(discriminator="role"),
]


def is_aborted(message: Message) -> bool:
    return isinstance(message, AssistantMessage) and message.stop_reason == "aborted"


def content_blocks(content: Content) -> list[ContentBlock]:
    """The content as blocks; a bare string is one text block."""
    return [TextContent(text=content)] if isinstance(content, str) else list(content)


def content_text(content: Content) -> str:
    """The text in `content`; image payloads are never included."""
    if isinstance(content, str):
        return content
    return "\n".join(block.text for block in content if isinstance(block, TextContent))


def image_blocks(content: Content) -> list[ImageContent]:
    """The image blocks in `content`, in the order they were written."""
    if isinstance(content, str):
        return []
    return [block for block in content if isinstance(block, ImageContent)]


__all__ = [
    "AssistantContent",
    "AssistantMessage",
    "BranchSummaryMessage",
    "CompactionSummaryMessage",
    "Content",
    "ContentBlock",
    "Delta",
    "ImageContent",
    "Message",
    "ModelError",
    "StopReason",
    "SystemMessage",
    "TextContent",
    "ThinkingContent",
    "ToolCallContent",
    "ToolResultMessage",
    "Usage",
    "UserMessage",
    "content_blocks",
    "content_text",
    "image_blocks",
    "is_aborted",
]
