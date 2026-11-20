"""LiteLLM wrapper: one request in, one normalized `AssistantMessage` out."""

from __future__ import annotations

import inspect
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import litellm
from dotenv import load_dotenv

from .convert import (
    delta_from_chunk,
    from_litellm_chunks,
    from_litellm_response,
    to_openai_messages,
)
from .estimate import estimated_usage
from .types import AssistantMessage, Delta, Message

DeltaHandler = Callable[[Delta], Awaitable[None] | None]


@dataclass(frozen=True, slots=True)
class LLMConfig:
    model: str
    api_key: str | None = None
    base_url: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    timeout_s: float | None = 120.0
    max_retries: int = 3
    # Anything else LiteLLM accepts, e.g. drop_params or reasoning_effort.
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> LLMConfig:
        load_dotenv()
        model = os.getenv("MODEL")
        if not model:
            raise ValueError(
                "MODEL is not set; copy .env.example to .env and fill it in"
            )
        return cls(
            model=model,
            api_key=os.getenv("API_KEY") or None,
            base_url=os.getenv("BASE_URL") or None,
            max_tokens=_positive_int_from_env("MAX_TOKENS"),
        )


class LLMClient:
    """Thin wrapper around `litellm.acompletion`.

    Request failures do not raise; they come back as an `AssistantMessage`
    with `stop_reason="error"` and `error_message` set. Cancellation still
    propagates, so callers can stop a run with `task.cancel()`.

    Pass `on_delta` to read the answer while it is being written. The returned
    message is the same in both modes, so callers never have to care.
    """

    def __init__(self, config: LLMConfig) -> None:
        self._config = config

    async def complete(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tool_choice: str = "auto",
        on_delta: DeltaHandler | None = None,
    ) -> AssistantMessage:
        requested_model = model or self._config.model
        started = time.perf_counter()

        request: dict[str, Any] = {
            "model": requested_model,
            # OpenAI's Chat Completions schema is LiteLLM's universal input
            # shape; LiteLLM translates it to each provider's native protocol.
            "messages": to_openai_messages(messages),
            "tools": tools or None,
            "tool_choice": tool_choice if tools else None,
            "temperature": (
                temperature if temperature is not None else self._config.temperature
            ),
            "max_tokens": (
                max_tokens if max_tokens is not None else self._config.max_tokens
            ),
            "api_key": self._config.api_key,
            "base_url": self._config.base_url,
            "timeout": self._config.timeout_s,
            "num_retries": self._config.max_retries,
        }
        request.update(self._config.extra)

        # Reasoning models reject temperature, so leave it unset whenever the
        # request asks for reasoning.
        if request.get("reasoning_effort") is not None:
            request["temperature"] = None

        if on_delta is None:
            try:
                response = await litellm.acompletion(**request)
            except Exception as exc:  # noqa: BLE001 - LiteLLM raises provider-specific errors
                return _error(requested_model, exc, started)
            return _with_usage(
                from_litellm_response(
                    response,
                    requested_model=requested_model,
                    duration_ms=_elapsed_ms(started),
                ),
                messages=messages,
                tools=tools,
            )

        streamed = await self._stream(
            request,
            requested_model=requested_model,
            on_delta=on_delta,
            started=started,
        )
        return _with_usage(streamed, messages=messages, tools=tools)

    async def _stream(
        self,
        request: dict[str, Any],
        *,
        requested_model: str,
        on_delta: DeltaHandler,
        started: float,
    ) -> AssistantMessage:
        # Ask for the trailing usage chunk; without it a streamed call reports
        # no tokens at all. Providers that do not know the field drop it, and
        # LLMConfig.extra can override it when a provider needs that.
        request.setdefault("stream_options", {"include_usage": True})
        request["stream"] = True

        chunks: list[Any] = []
        try:
            stream = await litellm.acompletion(**request)
            async for chunk in stream:
                chunks.append(chunk)
                delta = delta_from_chunk(chunk)
                if delta is not None:
                    result = on_delta(delta)
                    if inspect.isawaitable(result):
                        await result
        except Exception as exc:  # noqa: BLE001 - LiteLLM raises provider-specific errors
            if not chunks:
                return _error(requested_model, exc, started)
            # Keep what the model already produced so the UI does not lose it.
            partial = from_litellm_chunks(chunks, requested_model=requested_model)
            return partial.model_copy(
                update={
                    "stop_reason": "error",
                    "error_message": f"{type(exc).__name__}: {exc}",
                    "duration_ms": _elapsed_ms(started),
                }
            )

        return from_litellm_chunks(
            chunks,
            requested_model=requested_model,
            duration_ms=_elapsed_ms(started),
        )


def _elapsed_ms(started: float) -> float:
    return (time.perf_counter() - started) * 1000


def _positive_int_from_env(name: str) -> int | None:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _with_usage(
    message: AssistantMessage,
    *,
    messages: list[Message],
    tools: list[dict[str, Any]] | None,
) -> AssistantMessage:
    """Keep reported usage; estimate it only when the provider sent none.

    An empty error message is left at zero on purpose: nothing was generated,
    and inventing input tokens there would make the cost look real.
    """
    if message.usage.total_tokens > 0 or not message.content:
        return message
    return message.model_copy(
        update={"usage": estimated_usage(messages, tools, message)}
    )


def _error(requested_model: str, exc: Exception, started: float) -> AssistantMessage:
    return AssistantMessage(
        model=requested_model,
        stop_reason="error",
        error_message=f"{type(exc).__name__}: {exc}",
        duration_ms=_elapsed_ms(started),
    )
