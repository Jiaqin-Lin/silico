from __future__ import annotations

import json
from typing import Any, Literal

import litellm

from app.core.messages import (
    AssistantContent,
    AssistantMessage,
    CompactionSummaryMessage,
    Content,
    ContentBlock,
    Delta,
    ImageContent,
    Message,
    ModelError,
    StopReason,
    SystemMessage,
    TextContent,
    ThinkingContent,
    ToolCallContent,
    ToolResultMessage,
    Usage,
    UserMessage,
    content_text,
)

_SUMMARY_PREFIX = (
    "The conversation history before this point was compacted into the "
    "following summary:\n\n<summary>\n"
)
_SUMMARY_SUFFIX = "\n</summary>"

_NO_USER_IMAGE = "(image omitted: model does not support images)"
_NO_TOOL_IMAGE = "(tool image omitted: model does not support images)"
_ONLY_TOOL_IMAGE = "(image attached after the tool results)"

ImageHandling = Literal["send", "placeholder"]


def to_openai_messages(
    messages: list[Message], *, images: ImageHandling = "send"
) -> list[dict[str, Any]]:
    """Provider messages; `images="placeholder"` replaces them for a text model."""
    converted: list[dict[str, Any]] = []
    index = 0

    while index < len(messages):
        message = messages[index]
        if isinstance(message, SystemMessage):
            converted.append({"role": "system", "content": message.content})
        elif isinstance(message, UserMessage):
            converted.append(
                {
                    "role": "user",
                    "content": _user_content(message.content, images),
                }
            )
        elif isinstance(message, AssistantMessage):
            item = _assistant_message(message)
            if item is not None:
                converted.append(item)
        elif isinstance(message, ToolResultMessage):
            results, index = _tool_results(messages, index, images)
            converted.extend(results)
            continue
        elif isinstance(message, CompactionSummaryMessage):
            converted.append(
                {
                    "role": "user",
                    "content": _SUMMARY_PREFIX + message.summary + _SUMMARY_SUFFIX,
                }
            )
        index += 1

    return converted


def _user_content(content: Content, images: ImageHandling) -> Any:
    """A user message's content as OpenAI parts, a lone text part as its string."""
    blocks = content if images == "send" else _without_images(content, _NO_USER_IMAGE)
    parts = [_content_part(block) for block in blocks]
    parts = [part for part in parts if part.get("text") != ""]
    if len(parts) == 1 and parts[0].get("type") == "text":
        return parts[0]["text"]
    return parts or [{"type": "text", "text": "(empty message)"}]


def _tool_results(
    messages: list[Message], start: int, images: ImageHandling
) -> tuple[list[dict[str, Any]], int]:
    """One run of tool results, plus the user message their images need."""
    converted: list[dict[str, Any]] = []
    attachments: list[dict[str, Any]] = []
    index = start

    while index < len(messages) and isinstance(messages[index], ToolResultMessage):
        message = messages[index]
        blocks = message.content
        if images == "placeholder":
            blocks = _without_images(message.content, _NO_TOOL_IMAGE)
        text = content_text(blocks).strip()
        has_images = any(isinstance(block, ImageContent) for block in blocks)
        converted.append(
            {
                "role": "tool",
                "tool_call_id": message.tool_call_id,
                "name": message.tool_name,
                "content": text
                or (_ONLY_TOOL_IMAGE if has_images else "(no tool output)"),
            }
        )
        if images == "send":
            attachments.extend(
                _content_part(block) for block in blocks if _is_image(block)
            )
        index += 1

    if attachments:
        converted.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Attached image(s) from tool result:"},
                    *attachments,
                ],
            }
        )
    return converted, index


def _content_part(block: ContentBlock) -> dict[str, Any]:
    if isinstance(block, ImageContent):
        return {
            "type": "image_url",
            "image_url": {
                "url": f"data:{block.mime_type};base64,{block.data}",
            },
        }
    return {"type": "text", "text": block.text}


def _without_images(content: Content, placeholder: str) -> list[ContentBlock]:
    """Replace each run of images with one text block naming what was dropped."""
    replaced: list[ContentBlock] = []
    previous_was_placeholder = False
    for block in content:
        if isinstance(block, ImageContent):
            if not previous_was_placeholder:
                replaced.append(TextContent(text=placeholder))
            previous_was_placeholder = True
            continue
        replaced.append(block)
        previous_was_placeholder = block.text == placeholder
    return replaced


def _is_image(block: ContentBlock) -> bool:
    return isinstance(block, ImageContent)


def _assistant_message(message: AssistantMessage) -> dict[str, Any] | None:
    tool_calls = message.tool_calls
    text = message.text

    if not text and not tool_calls:
        return None

    item: dict[str, Any] = {"role": "assistant", "content": text or None}

    if tool_calls:
        item["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": json.dumps(call.arguments, ensure_ascii=False),
                },
            }
            for call in tool_calls
        ]
    return item


def from_litellm_response(
    response: Any,
    *,
    requested_model: str,
    duration_ms: float | None = None,
) -> AssistantMessage:
    choices = _get(response, "choices") or []
    if not choices:
        return _error_message(
            "provider returned no choices", requested_model, duration_ms
        )

    choice = choices[0]
    raw_message = _get(choice, "message")
    if raw_message is None:
        return _error_message(
            "provider returned no message", requested_model, duration_ms
        )

    content: list[AssistantContent] = []
    thinking = _reasoning_text(raw_message)
    if thinking:
        content.append(ThinkingContent(thinking=thinking))

    text = _message_text(_get(raw_message, "content"))
    if text:
        content.append(TextContent(text=text))

    raw_tool_calls = _get(raw_message, "tool_calls") or []
    for index, raw_call in enumerate(raw_tool_calls):
        function = _get(raw_call, "function")
        name = _get(function, "name") or ""
        arguments, arguments_error = _parse_arguments(_get(function, "arguments"))
        call_id = _get(raw_call, "id") or f"call_{index}"
        content.append(
            ToolCallContent(
                id=call_id,
                name=name,
                arguments=arguments,
                arguments_error=arguments_error,
            )
        )

    stop_reason, error_message = _map_finish_reason(
        _get(choice, "finish_reason"),
        has_tool_calls=bool(raw_tool_calls),
    )
    model = _get(response, "model") or requested_model

    return AssistantMessage(
        content=content,
        model=str(model),
        usage=_map_usage(_get(response, "usage"), cost_usd=_response_cost(response)),
        stop_reason=stop_reason,
        error_message=error_message,
        error=(
            ModelError(type="provider_stop", message=error_message)
            if error_message is not None
            else None
        ),
        duration_ms=duration_ms,
    )


def delta_from_chunk(chunk: Any) -> Delta | None:
    choices = _get(chunk, "choices") or []
    if not choices:
        return None

    delta = _get(choices[0], "delta")
    if delta is None:
        return None

    thinking = _reasoning_text(delta)
    if thinking:
        return Delta(kind="thinking", text=thinking)

    content = _get(delta, "content")
    if isinstance(content, str) and content:
        return Delta(kind="text", text=content)
    return None


def from_litellm_chunks(
    chunks: list[Any],
    *,
    requested_model: str,
    duration_ms: float | None = None,
) -> AssistantMessage:
    text_parts: list[str] = []
    thinking_parts: list[str] = []
    tool_calls: dict[int, dict[str, str]] = {}
    finish_reason: Any = None
    raw_usage: Any = None
    model = requested_model

    for chunk in chunks:
        model = _get(chunk, "model") or model
        usage_candidate = _get(chunk, "usage")
        if usage_candidate is not None:
            raw_usage = usage_candidate

        choices = _get(chunk, "choices") or []
        if not choices:
            continue

        choice = choices[0]
        finish_reason = _get(choice, "finish_reason") or finish_reason
        delta = _get(choice, "delta")
        if delta is None:
            delta = _get(choice, "message")
        if delta is None:
            continue

        thinking = _reasoning_text(delta)
        if thinking:
            thinking_parts.append(thinking)

        text = _get(delta, "content")
        if isinstance(text, str) and text:
            text_parts.append(text)

        for position, raw_call in enumerate(_get(delta, "tool_calls") or []):
            _merge_tool_call(tool_calls, raw_call, position)

    content: list[AssistantContent] = []
    if thinking_parts:
        content.append(ThinkingContent(thinking="".join(thinking_parts)))

    answer = "".join(text_parts)
    if answer:
        content.append(TextContent(text=answer))

    for position in sorted(tool_calls):
        slot = tool_calls[position]
        if not slot["name"]:
            continue
        arguments, arguments_error = _parse_arguments(slot["arguments"])
        content.append(
            ToolCallContent(
                id=slot["id"] or f"call_{position}",
                name=slot["name"],
                arguments=arguments,
                arguments_error=arguments_error,
            )
        )

    stop_reason, error_message = _map_finish_reason(
        finish_reason,
        has_tool_calls=bool(tool_calls),
    )
    usage = _map_usage(raw_usage)
    if raw_usage is not None:
        cost_usd = _token_cost(str(model), usage)
        if cost_usd is not None:
            usage = usage.model_copy(update={"cost_usd": cost_usd})

    return AssistantMessage(
        content=content,
        model=str(model),
        usage=usage,
        stop_reason=stop_reason,
        error_message=error_message,
        error=(
            ModelError(type="provider_stop", message=error_message)
            if error_message is not None
            else None
        ),
        duration_ms=duration_ms,
    )


def _merge_tool_call(
    calls: dict[int, dict[str, str]],
    raw: Any,
    fallback_index: int,
) -> None:
    raw_index = _get(raw, "index")
    position = fallback_index if raw_index is None else int(raw_index)
    slot = calls.setdefault(position, {"id": "", "name": "", "arguments": ""})

    call_id = _get(raw, "id")
    if call_id:
        slot["id"] = str(call_id)

    function = _get(raw, "function")
    name = _get(function, "name")
    if name:
        slot["name"] = str(name)

    arguments = _get(function, "arguments")
    if isinstance(arguments, dict):
        slot["arguments"] = json.dumps(arguments, ensure_ascii=False)
    elif isinstance(arguments, str):
        slot["arguments"] += arguments


def _get(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""

    parts: list[str] = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict) and part.get("type") == "text":
            parts.append(str(part.get("text", "")))
        elif getattr(part, "type", None) == "text":
            parts.append(str(getattr(part, "text", "")))
    return "".join(parts)


def _parse_arguments(raw: Any) -> tuple[dict[str, Any], str | None]:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}, None
    if isinstance(raw, dict):
        return raw, None
    if not isinstance(raw, str):
        return {}, f"tool arguments must be a JSON object, got {type(raw).__name__}"

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return (
            {},
            f"tool arguments are not valid JSON: {exc}; raw arguments: {raw[:1000]}",
        )

    if not isinstance(parsed, dict):
        return {}, f"tool arguments must be a JSON object; raw arguments: {raw[:1000]}"
    return parsed, None


def _map_finish_reason(
    reason: Any, *, has_tool_calls: bool
) -> tuple[StopReason, str | None]:
    if reason is None:
        return ("tool_use" if has_tool_calls else "stop"), None

    value = str(getattr(reason, "value", reason))
    if value in ("stop", "end"):
        return "stop", None
    if value == "length":
        return "length", None
    if value in ("function_call", "tool_calls"):
        return "tool_use", None
    return "error", f"Provider finish_reason: {value}"


def _reasoning_text(raw: Any) -> str:
    if raw is None:
        return ""
    for key in ("reasoning_content", "reasoning"):
        value = _get(raw, key)
        if isinstance(value, str) and value:
            return value
    return ""


def _token_cost(model: str, usage: Usage) -> float | None:
    try:
        prompt_cost, completion_cost = litellm.cost_per_token(
            model=model,
            prompt_tokens=usage.input_tokens,
            completion_tokens=usage.output_tokens,
            cache_read_input_tokens=usage.cache_read_tokens,
            cache_creation_input_tokens=usage.cache_write_tokens,
        )
    except Exception:  # noqa: BLE001 - pricing lookup is optional
        return None
    return float(prompt_cost + completion_cost)


def _map_usage(raw: Any, *, cost_usd: float | None = None) -> Usage:
    if raw is None:
        return Usage()

    prompt_tokens = int(_get(raw, "prompt_tokens") or 0)
    output_tokens = int(_get(raw, "completion_tokens") or 0)

    details = _get(raw, "prompt_tokens_details")
    cache_read_tokens = int(
        _get(details, "cached_tokens")
        or _get(raw, "cache_read_input_tokens")
        or _get(raw, "prompt_cache_hit_tokens")
        or _get(raw, "cached_tokens")
        or 0
    )
    cache_write_tokens = int(
        _get(details, "cache_write_tokens")
        or _get(details, "cache_creation_tokens")
        or _get(raw, "cache_creation_input_tokens")
        or 0
    )

    # LiteLLM normalizes prompt_tokens to the full prompt: OpenAI, DeepSeek and
    # Gemini already include cached tokens, while Anthropic's raw input_tokens
    # excludes cache reads and writes (LiteLLM adds them back). Keep this
    # package's input_tokens uncached so total_tokens stays the provider total.
    input_tokens = max(0, prompt_tokens - cache_read_tokens - cache_write_tokens)

    return Usage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
        total_tokens=input_tokens
        + output_tokens
        + cache_read_tokens
        + cache_write_tokens,
        cost_usd=cost_usd,
    )


def _response_cost(response: Any) -> float | None:
    try:
        cost = litellm.completion_cost(completion_response=response)
    except Exception:
        return None
    return float(cost) if cost is not None else None


def _error_message(
    text: str, requested_model: str, duration_ms: float | None
) -> AssistantMessage:
    return AssistantMessage(
        model=requested_model,
        stop_reason="error",
        error_message=text,
        error=ModelError(type="provider_payload", message=text),
        duration_ms=duration_ms,
    )
