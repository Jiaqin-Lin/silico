from __future__ import annotations

import json
from math import ceil
from typing import Any

from app.core.messages import (
    AssistantMessage,
    BranchSummaryMessage,
    CompactionSummaryMessage,
    Content,
    ImageContent,
    Message,
    SystemMessage,
    TextContent,
    ThinkingContent,
    ToolCallContent,
    ToolResultMessage,
    Usage,
    UserMessage,
)

CHARS_PER_TOKEN = 3.5
ESTIMATED_IMAGE_CHARS = 4800

_CJK_RANGES = (
    (0x3040, 0x30FF),
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xAC00, 0xD7AF),
    (0xF900, 0xFAFF),
    (0xFF00, 0xFFEF),
)


def _is_cjk(char: str) -> bool:
    code = ord(char)
    return any(start <= code <= end for start, end in _CJK_RANGES)


def estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = sum(1 for char in text if _is_cjk(char))
    other = len(text) - cjk
    return cjk + ceil(other / CHARS_PER_TOKEN)


def estimate_content_tokens(content: Content) -> int:
    """Text as written, plus a fixed allowance for each inline image."""
    tokens = 0
    images = 0
    for block in content:
        if isinstance(block, TextContent):
            tokens += estimate_text_tokens(block.text)
        elif isinstance(block, ImageContent):
            images += 1
    return tokens + images * ceil(ESTIMATED_IMAGE_CHARS / CHARS_PER_TOKEN)


def estimate_message_tokens(message: Message) -> int:
    if isinstance(message, (CompactionSummaryMessage, BranchSummaryMessage)):
        return estimate_text_tokens(message.summary)

    if isinstance(message, SystemMessage):
        return estimate_text_tokens(message.content)

    if isinstance(message, (UserMessage, ToolResultMessage)):
        return estimate_content_tokens(message.content)

    if isinstance(message, AssistantMessage):
        parts: list[str] = []
        for block in message.content:
            if isinstance(block, TextContent):
                parts.append(block.text)
            elif isinstance(block, ThinkingContent):
                parts.append(block.thinking)
            elif isinstance(block, ToolCallContent):
                parts.append(block.name + _json(block.arguments))
        return estimate_text_tokens("".join(parts))

    return 0


def estimate_messages_tokens(messages: list[Message]) -> int:
    return sum(estimate_message_tokens(message) for message in messages)


def conversation_tokens(messages: list[Message]) -> int:
    """Tokens in the conversation; system messages are prompt state."""
    return estimate_messages_tokens(
        [message for message in messages if not isinstance(message, SystemMessage)]
    )


def estimate_tools_tokens(tools: list[dict[str, Any]] | None) -> int:
    if not tools:
        return 0
    return estimate_text_tokens(_json(tools))


def context_tokens(
    messages: list[Message], tools: list[dict[str, Any]] | None = None
) -> int:
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if (
            isinstance(message, AssistantMessage)
            and message.stop_reason not in ("error", "aborted")
            and message.usage.total_tokens > 0
        ):
            trailing = estimate_messages_tokens(messages[index + 1 :])
            return message.usage.total_tokens + trailing
    return estimate_messages_tokens(messages) + estimate_tools_tokens(tools)


def estimated_usage(
    messages: list[Message],
    tools: list[dict[str, Any]] | None,
    reply: AssistantMessage,
) -> Usage:
    input_tokens = estimate_messages_tokens(messages) + estimate_tools_tokens(tools)
    output_tokens = estimate_message_tokens(reply)
    return Usage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
        estimated=True,
    )


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)
