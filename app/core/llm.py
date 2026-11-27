from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from .messages import AssistantMessage, Delta, Message

DeltaHandler = Callable[[Delta], Awaitable[None] | None]


class StreamFn(Protocol):
    @property
    def model(self) -> str:
        ...

    async def complete(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        on_delta: DeltaHandler | None = None,
    ) -> AssistantMessage:
        ...
