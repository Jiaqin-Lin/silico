"""Ask the model for a structured summary of the turns being dropped.

The conversation is serialized as text, not replayed as messages: otherwise the
model treats the summary request as a conversation to continue. The summary is
followed by the files the dropped tool calls declared they touched.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from app.core.llm import StreamFn, StreamOptions, StreamRequest
from app.core.messages import AssistantMessage, SystemMessage, TextContent, UserMessage
from app.core.tools import Tool
from app.llm.errors import is_context_overflow

from .errors import CompactionError
from .prepare import Preparation
from .resources import collect_resources, format_file_operations
from .serialize import serialize_conversation

SUMMARIZATION_SYSTEM_PROMPT = (
    "You are a context summarization assistant. Your task is to read a "
    "conversation between a user and an AI assistant, then produce a structured "
    "summary following the exact format specified.\n\n"
    "Do NOT continue the conversation. Do NOT respond to any questions in the "
    "conversation. ONLY output the structured summary."
)


@dataclass(frozen=True, slots=True)
class Summary:
    """Summary text and the files behind it, as stored on the entry."""

    text: str
    read_files: tuple[str, ...] = ()
    modified_files: tuple[str, ...] = ()


async def summarize(
    llm: StreamFn,
    preparation: Preparation,
    *,
    tools: Sequence[Tool] = (),
    model: str | None = None,
    instructions: str | None = None,
) -> Summary:
    """One summary request; raises `CompactionError` when it does not produce text."""
    prompt = _UPDATE_PROMPT if preparation.previous_summary else _INITIAL_PROMPT
    if instructions:
        prompt = f"{prompt}\n\nAdditional focus: {instructions}"

    parts = [
        f"<conversation>\n{serialize_conversation(preparation.messages)}\n"
        "</conversation>"
    ]
    if preparation.previous_summary:
        parts.append(
            f"<previous-summary>\n{preparation.previous_summary}\n</previous-summary>"
        )
    parts.append(prompt)

    text = await complete_summary(
        llm, "\n\n".join(parts), model=model, what="summarization"
    )

    operations = collect_resources(preparation.messages, tools)
    operations.include(
        preparation.previous_read_files, preparation.previous_modified_files
    )
    read_files, modified_files = operations.lists()
    text += format_file_operations(read_files, modified_files)
    return Summary(
        text=text,
        read_files=tuple(read_files),
        modified_files=tuple(modified_files),
    )


async def complete_summary(
    llm: StreamFn, prompt: str, *, model: str | None, what: str
) -> str:
    """Send one summarization request and return its text, or raise."""
    reply = await llm(
        StreamRequest(
            messages=[
                SystemMessage(content=SUMMARIZATION_SYSTEM_PROMPT),
                UserMessage(content=[TextContent(text=prompt)]),
            ],
            options=StreamOptions(model=model),
        )
    )

    failure = _summary_failure(reply, what)
    if failure is not None:
        raise CompactionError(failure)
    summary = reply.text.strip()
    if not summary:
        raise CompactionError(f"{what} returned no text")
    return summary


def needs_recovery(message: AssistantMessage, max_tokens: int | None) -> bool:
    """Whether this turn should be compacted and retried once."""
    if is_context_overflow(message):
        return True
    return (
        message.stop_reason == "length"
        and not message.tool_calls
        and max_tokens is not None
        and message.usage.output_tokens < max_tokens
    )


def _summary_failure(reply: AssistantMessage, what: str) -> str | None:
    if reply.stop_reason == "error":
        return f"{what} failed: {reply.error_message or 'unknown error'}"
    if reply.stop_reason == "length":
        return f"{what} hit the output token limit"
    if reply.tool_calls:
        return f"{what} attempted to call a tool"
    return None


_INITIAL_PROMPT = (
    "The messages above are a conversation to summarize. Create a structured "
    "context checkpoint summary that another LLM will use to continue the "
    "work.\n\n"
    "Use this EXACT format:\n\n"
    "## Goal\n"
    "[What is the user trying to accomplish? Can be multiple items if the "
    "session covers different tasks.]\n\n"
    "## Constraints & Preferences\n"
    "- [Any constraints, preferences, or requirements mentioned by user]\n"
    '- [Or "(none)" if none were mentioned]\n\n'
    "## Progress\n"
    "### Done\n"
    "- [x] [Completed tasks/changes]\n\n"
    "### In Progress\n"
    "- [ ] [Current work]\n\n"
    "### Blocked\n"
    "- [Issues preventing progress, if any]\n\n"
    "## Key Decisions\n"
    "- **[Decision]**: [Brief rationale]\n\n"
    "## Next Steps\n"
    "1. [Ordered list of what should happen next]\n\n"
    "## Critical Context\n"
    "- [Any data, examples, or references needed to continue]\n"
    '- [Or "(none)" if not applicable]\n\n'
    "Keep each section concise. Preserve exact file paths, function names, "
    "and error messages."
)

_UPDATE_PROMPT = (
    "The messages above are NEW conversation messages to incorporate into the "
    "existing summary provided in <previous-summary> tags.\n\n"
    "Update the existing structured summary with new information. RULES:\n"
    "- PRESERVE all existing information from the previous summary\n"
    "- ADD new progress, decisions, and context from the new messages\n"
    '- UPDATE the Progress section: move items from "In Progress" to '
    '"Done" when completed\n'
    '- UPDATE "Next Steps" based on what was accomplished\n'
    "- PRESERVE exact file paths, function names, and error messages\n"
    "- If something is no longer relevant, you may remove it\n\n"
    "Use this EXACT format:\n\n"
    "## Goal\n"
    "[Preserve existing goals, add new ones if the task expanded]\n\n"
    "## Constraints & Preferences\n"
    "- [Preserve existing, add new ones discovered]\n\n"
    "## Progress\n"
    "### Done\n"
    "- [x] [Include previously done items AND newly completed items]\n\n"
    "### In Progress\n"
    "- [ ] [Current work - update based on progress]\n\n"
    "### Blocked\n"
    "- [Current blockers - remove if resolved]\n\n"
    "## Key Decisions\n"
    "- **[Decision]**: [Brief rationale] (preserve all previous, add new)\n\n"
    "## Next Steps\n"
    "1. [Update based on current state]\n\n"
    "## Critical Context\n"
    "- [Preserve important context, add new if needed]\n\n"
    "Keep each section concise. Preserve exact file paths, function names, "
    "and error messages."
)

__all__ = [
    "SUMMARIZATION_SYSTEM_PROMPT",
    "Summary",
    "complete_summary",
    "needs_recovery",
    "summarize",
]
