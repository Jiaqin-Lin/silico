"""Telling a context overflow apart from every other failed request."""

from __future__ import annotations

from app.core.messages import TextContent
from app.llm.errors import is_context_overflow
from tests.fakes import assistant


def test_overflow_and_rate_limit_are_told_apart() -> None:
    assert is_context_overflow(
        assistant(
            stop_reason="error",
            error_message="Your input exceeds the context window of this model",
        )
    )
    assert is_context_overflow(
        assistant(
            stop_reason="error",
            error_message="context_length_exceeded: too many tokens",
        )
    )
    assert not is_context_overflow(
        assistant(
            stop_reason="error",
            error_message="Rate limit reached: too many tokens per minute",
        )
    )
    assert not is_context_overflow(assistant(stop_reason="error"))
    assert not is_context_overflow(assistant(TextContent(text="fine")))
