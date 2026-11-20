"""Rough token counts for when the provider reports nothing.

The base rule is the one pi uses: about 3.5 characters per token. That holds
for English and code. Chinese, Japanese and Korean are denser, roughly one
token per character, so those characters are counted one for one. Still an
estimate: the `Usage` it lands in is marked `estimated=True` and carries no
cost.
"""

from __future__ import annotations

import json
from math import ceil
from typing import Any

from app.core.messages import (
    AssistantMessage,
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

# Ranges where one character is usually about one token.
_CJK_RANGES = (
    (0x3040, 0x30FF),  # kana
    (0x3400, 0x4DBF),  # extension A
    (0x4E00, 0x9FFF),  # unified ideographs
    (0xAC00, 0xD7AF),  # hangul syllables
    (0xF900, 0xFAFF),  # compatibility ideographs
    (0xFF00, 0xFFEF),  # full-width forms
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


def estimate_message_tokens(message: Message) -> int:
    if isinstance(message, (SystemMessage, UserMessage, ToolResultMessage)):
        return estimate_text_tokens(message.content)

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


def estimate_tools_tokens(tools: list[dict[str, Any]] | None) -> int:
    if not tools:
        return 0
    return estimate_text_tokens(_json(tools))


def estimated_usage(
    messages: list[Message],
    tools: list[dict[str, Any]] | None,
    reply: AssistantMessage,
) -> Usage:
    """A full request/response estimate, used only when the provider is silent."""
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
