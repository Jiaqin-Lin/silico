from __future__ import annotations

import re
from typing import Any

from app.core.messages import AssistantMessage, ModelError

MAX_BODY_CHARS = 4000


def model_error(exc: BaseException) -> ModelError:
    sources: list[BaseException] = [exc]
    inner = getattr(exc, "original_exception", None)
    if isinstance(inner, BaseException):
        sources.append(inner)

    return ModelError(
        type=type(exc).__name__,
        message=str(exc) or repr(exc),
        provider=_first_text(sources, "llm_provider"),
        status_code=_status_code(sources),
        body=_first_body(sources),
    )


def _status_code(sources: list[BaseException]) -> int | None:
    for source in sources:
        value = getattr(source, "status_code", None)
        if isinstance(value, int):
            return value
    return None


def _first_body(sources: list[BaseException]) -> str | None:
    for source in sources:
        body = _response_body(getattr(source, "response", None))
        if body is not None:
            return body
    return None


def _first_text(sources: list[BaseException], attribute: str) -> str | None:
    for source in sources:
        value = getattr(source, attribute, None)
        if isinstance(value, str) and value:
            return value
    return None


def _response_body(response: Any) -> str | None:
    if response is None:
        return None
    for attribute in ("text", "content"):
        try:
            value = getattr(response, attribute, None)
        except Exception:
            return None
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
        if isinstance(value, str):
            trimmed = value.strip()
            if trimmed:
                return trimmed[:MAX_BODY_CHARS]
    return None


_OVERFLOW_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"prompt (?:is )?too long",
        r"prompt exceeds max length",
        r"request_too_large",
        r"input is too long for requested model",
        r"exceeds the context window",
        r"exceeds (?:the )?(?:model'?s )?maximum context length",
        r"context window exceeded",
        r"input token count.*exceeds the maximum",
        r"maximum prompt length is \d+",
        r"reduce the length of the messages",
        r"maximum context length is \d+ tokens",
        r"exceeds (?:the )?maximum allowed input length",
        r"input \(\d+ tokens\) is longer than the model'?s context length",
        r"exceeds the limit of \d+",
        r"exceeds the available context size",
        r"greater than the context length",
        r"context window exceeds limit",
        r"exceeded model token limit",
        r"too large for model with \d+ maximum context length",
        r"context[_ ]length[_ ]exceeded",
        r"too many tokens",
        r"token limit exceeded",
    )
)

_NON_OVERFLOW_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"rate limit",
        r"too many requests",
    )
)


def is_context_overflow(message: AssistantMessage) -> bool:
    """Whether a failed request failed because the conversation is too long."""
    if message.stop_reason != "error" or not message.error_message:
        return False
    text = message.error_message
    if any(pattern.search(text) for pattern in _NON_OVERFLOW_PATTERNS):
        return False
    return any(pattern.search(text) for pattern in _OVERFLOW_PATTERNS)
