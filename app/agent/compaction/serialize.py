"""Serialize messages to text for a summary request.

A summary is asked for in text, not replayed as messages: otherwise the model
treats the request as a conversation to continue. The format, the tool-result
budget, and the omission of thinking are copied from pi's `utils.ts`.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from app.core.messages import (
    AssistantMessage,
    BranchSummaryMessage,
    CompactionSummaryMessage,
    Message,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
    content_text,
)

from ..context import render_branch_summary

TOOL_RESULT_MAX_CHARS = 2000

_SUMMARY_PREFIX = (
    "The conversation history before this point was compacted into the "
    "following summary:\n\n<summary>\n"
)
_SUMMARY_SUFFIX = "\n</summary>"


def serialize_conversation(messages: Sequence[Message]) -> str:
    """Render messages as the plain text a summarization prompt carries."""
    parts: list[str] = []
    for message in messages:
        if isinstance(message, UserMessage):
            content = content_text(message.content)
            if content:
                parts.append(f"[User]: {content}")
        elif isinstance(message, AssistantMessage):
            if message.text:
                parts.append(f"[Assistant]: {message.text}")
            calls = [_describe_call(call) for call in message.tool_calls]
            if calls:
                parts.append(f"[Assistant tool calls]: {'; '.join(calls)}")
        elif isinstance(message, ToolResultMessage):
            content = content_text(message.content).strip()
            if content:
                parts.append(f"[Tool result]: {_truncate(content)}")
        elif isinstance(message, BranchSummaryMessage):
            parts.append(f"[User]: {render_branch_summary(message.summary)}")
        elif isinstance(message, CompactionSummaryMessage):
            parts.append(f"[User]: {_SUMMARY_PREFIX}{message.summary}{_SUMMARY_SUFFIX}")
    return "\n\n".join(parts)


def _describe_call(call: ToolCallContent) -> str:
    arguments = ", ".join(
        f"{name}={json.dumps(value, ensure_ascii=False)}"
        for name, value in call.arguments.items()
    )
    return f"{call.name}({arguments})"


def _truncate(text: str) -> str:
    if len(text) <= TOOL_RESULT_MAX_CHARS:
        return text
    truncated = len(text) - TOOL_RESULT_MAX_CHARS
    keep = text[:TOOL_RESULT_MAX_CHARS]
    return f"{keep}\n\n[... {truncated} more characters truncated]"


__all__ = ["TOOL_RESULT_MAX_CHARS", "serialize_conversation"]
