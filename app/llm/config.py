from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.settings import Settings


@dataclass(frozen=True, slots=True)
class LLMConfig:
    model: str
    api_key: str | None = None
    base_url: str | None = None
    temperature: float | None = None
    timeout_s: float | None = 120.0
    max_retries: int = 3
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_settings(cls, settings: Settings) -> LLMConfig:
        return cls(
            model=settings.require_model(),
            api_key=settings.api_key,
            base_url=settings.base_url,
        )


__all__ = ["LLMConfig"]
