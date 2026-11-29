from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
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
class StreamOptions:
    """Model settings for one request; the stream function may ignore any of them."""

    model: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    thinking_level: ThinkingLevel | None = None


@dataclass(frozen=True, slots=True)
class StreamRequest:
    """Everything one provider call needs, already converted for the provider."""

    messages: list[Message] = field(default_factory=list)
    tools: list[dict[str, Any]] | None = None
    options: StreamOptions = field(default_factory=StreamOptions)


class StreamFn(Protocol):
    """Returns one assistant message, reporting text and thinking as deltas.

    The implementation must not raise for provider failures: encode them in the
    returned message as `stop_reason="error"` with `error_message`. It may raise
    for infrastructure failures, which end the run and are reported by the session.
    """

    @property
    def model(self) -> str: ...

    async def __call__(
        self,
        request: StreamRequest,
        *,
        on_delta: DeltaHandler | None = None,
    ) -> AssistantMessage: ...


__all__ = [
    "DeltaHandler",
    "StreamFn",
    "StreamOptions",
    "StreamRequest",
    "THINKING_LEVELS",
    "ThinkingLevel",
]
