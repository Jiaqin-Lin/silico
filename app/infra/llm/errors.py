"""Turning whatever a provider raised into something worth keeping.

The run reports one short line. Reading the trace later wants more: what kind
of failure, which status, and what the provider actually said. None of that is
worth a retry decision here -- the client already lets LiteLLM retry -- so this
only records.
"""

from __future__ import annotations

from typing import Any

from app.core.messages import ModelError

# Provider error bodies can be an entire HTML page. Enough to recognise, not
# enough to fill the database.
MAX_BODY_CHARS = 4000


def model_error(exc: BaseException) -> ModelError:
    """Describe an exception in the terms a reader of the trace needs."""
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
    # httpx.Response.text raises when the body was never read.
    for attribute in ("text", "content"):
        try:
            value = getattr(response, attribute, None)
        except Exception:  # noqa: BLE001 - reading a body is best effort
            return None
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
        if isinstance(value, str):
            trimmed = value.strip()
            if trimmed:
                return trimmed[:MAX_BODY_CHARS]
    return None
