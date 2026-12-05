from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from .messages import AssistantMessage, Delta, Message

DeltaHandler = Callable[[Delta], Awaitable[None] | None]
ThinkingLevel = Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"]
THINKING_LEVELS: tuple[ThinkingLevel, ...] = (
    "off",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)


@dataclass(frozen=True, slots=True)
class ModelInfo:
    """What a model can read, as declared by the models file."""

    input: tuple[Literal["text", "image"], ...] = ("text",)

    def __post_init__(self) -> None:
        if not self.input:
            raise ValueError("a model must declare at least one input modality")
        if len(set(self.input)) != len(self.input):
            raise ValueError("model input modalities must be unique")

    @property
    def accepts_images(self) -> bool:
        """Whether images may be sent to this model."""
        return "image" in self.input


class ModelCatalog(Protocol):
    """The model table a session checks before it stores a model choice."""

    def model_info(self, model: str) -> ModelInfo: ...


@dataclass(frozen=True, slots=True)
class ModelOption:
    """One model a build allows, as a picker needs to show it."""

    model: str
    info: ModelInfo
    available: bool = True


@dataclass(frozen=True, slots=True)
class ProviderOption:
    """One provider and whether the settings page has a usable key for it."""

    name: str
    base_url: str | None = None
    requires_key: bool = True
    configured: bool = False
    key_hint: str | None = None


@dataclass(frozen=True, slots=True)
class StreamOptions:
    """One request's model plus the settings the provider may ignore."""

    model: str
    temperature: float | None = None
    max_tokens: int | None = None
    thinking_level: ThinkingLevel | None = None


@dataclass(frozen=True, slots=True)
class StreamRequest:
    """Everything one provider call needs, already converted for the provider."""

    messages: list[Message]
    options: StreamOptions
    tools: list[dict[str, Any]] | None = None


class StreamFn(Protocol):
    """Returns one assistant message, reporting text and thinking as deltas.

    The implementation must not raise for provider failures: encode them in the
    returned message as `stop_reason="error"` with `error_message`. It may raise
    for infrastructure failures, which end the run and are reported by the session.
    """

    @property
    def model(self) -> str:
        """The model this function uses when a request does not name one."""
        ...

    async def __call__(
        self,
        request: StreamRequest,
        *,
        on_delta: DeltaHandler | None = None,
    ) -> AssistantMessage: ...


__all__ = [
    "DeltaHandler",
    "ModelCatalog",
    "ModelInfo",
    "ModelOption",
    "ProviderOption",
    "StreamFn",
    "StreamOptions",
    "StreamRequest",
    "THINKING_LEVELS",
    "ThinkingLevel",
]
