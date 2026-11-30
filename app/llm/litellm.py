from __future__ import annotations

import inspect
import time
from typing import Any

import litellm

from app.core.llm import DeltaHandler, StreamRequest, ThinkingLevel
from app.core.messages import AssistantMessage, Message

from .config import LLMConfig
from .convert import (
    delta_from_chunk,
    from_litellm_chunks,
    from_litellm_response,
    to_openai_messages,
)
from .errors import model_error
from .estimate import estimated_usage


class LLMClient:
    def __init__(self, config: LLMConfig) -> None:
        self._config = config

    @property
    def model(self) -> str:
        """The model used when a request does not name one."""
        return self._config.model

    async def __call__(
        self,
        request: StreamRequest,
        *,
        on_delta: DeltaHandler | None = None,
    ) -> AssistantMessage:
        return await self.complete(
            request.messages,
            request.tools,
            model=request.options.model,
            temperature=request.options.temperature,
            max_tokens=request.options.max_tokens,
            thinking_level=request.options.thinking_level,
            on_delta=on_delta,
        )

    async def complete(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        thinking_level: ThinkingLevel | None = None,
        tool_choice: str = "auto",
        on_delta: DeltaHandler | None = None,
    ) -> AssistantMessage:
        requested_model = model or self._config.model
        model_info = self._config.model_info(requested_model)
        provider = self._config.provider_for(requested_model)
        started = time.perf_counter()

        request: dict[str, Any] = {
            "model": requested_model,
            "messages": to_openai_messages(
                messages,
                images="send" if model_info.accepts_images else "placeholder",
            ),
            "tools": tools or None,
            "tool_choice": tool_choice if tools else None,
            "temperature": (
                temperature if temperature is not None else self._config.temperature
            ),
            "max_tokens": max_tokens,
            "api_key": provider.api_key,
            "base_url": provider.base_url,
            "timeout": self._config.timeout_s,
            "num_retries": self._config.max_retries,
        }
        request.update(self._config.extra)
        _apply_thinking_level(request, thinking_level)

        if request.get("reasoning_effort") is not None:
            request["temperature"] = None

        if on_delta is None:
            try:
                response = await litellm.acompletion(**request)
            except Exception as exc:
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
        except Exception as exc:
            if not chunks:
                return _error(requested_model, exc, started)
            partial = from_litellm_chunks(chunks, requested_model=requested_model)
            return partial.model_copy(
                update={
                    "stop_reason": "error",
                    "error_message": f"{type(exc).__name__}: {exc}",
                    "error": model_error(exc),
                    "duration_ms": _elapsed_ms(started),
                }
            )

        return from_litellm_chunks(
            chunks,
            requested_model=requested_model,
            duration_ms=_elapsed_ms(started),
        )


def _apply_thinking_level(request: dict[str, Any], level: ThinkingLevel | None) -> None:
    """Translate a stored level into the provider argument litellm understands."""
    if level is None:
        return
    if level == "off":
        request.pop("reasoning_effort", None)
        return
    request["reasoning_effort"] = level


def _elapsed_ms(started: float) -> float:
    return (time.perf_counter() - started) * 1000


def _with_usage(
    message: AssistantMessage,
    *,
    messages: list[Message],
    tools: list[dict[str, Any]] | None,
) -> AssistantMessage:
    if message.usage.total_tokens > 0 or not message.content:
        return message
    return message.model_copy(
        update={"usage": estimated_usage(messages, tools, message)}
    )


def _error(requested_model: str, exc: Exception, started: float) -> AssistantMessage:
    detail = model_error(exc)
    return AssistantMessage(
        model=requested_model,
        stop_reason="error",
        error_message=f"{detail.type}: {detail.message}",
        error=detail,
        duration_ms=_elapsed_ms(started),
    )
