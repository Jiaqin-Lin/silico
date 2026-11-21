from __future__ import annotations

from typing import Any

from app.core.messages import ModelError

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
