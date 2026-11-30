"""What a tree leaves behind: the abandoned branch and the summary over it.

The branch being left is the part of the current path the target path does not
contain. Collecting it is pure path arithmetic; the summary over it is the
caller's decision (`tree(..., summarize=True)`). The preamble, prompt, and file
list format are copied from pi's `branch-summarization.ts` and `utils.ts`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from app.core.llm import StreamFn
from app.core.messages import (
    BranchSummaryMessage,
    CompactionSummaryMessage,
    Message,
    SystemMessage,
    ToolResultMessage,
)
from app.core.tools import Tool
from app.llm.estimate import estimate_message_tokens
from app.store import Entry
from app.store.projection import entry_message

from .resources import collect_resources, format_file_operations
from .serialize import serialize_conversation
from .summarize import Summary, complete_summary

BRANCH_SUMMARY_PREAMBLE = (
    "The user explored a different conversation branch before returning here.\n"
    "Summary of that exploration:\n\n"
)

BRANCH_SUMMARY_PROMPT = (
    "Create a structured summary of this conversation branch for context when "
    "returning later.\n\n"
    "Use this EXACT format:\n\n"
    "## Goal\n"
    "[What was the user trying to accomplish in this branch?]\n\n"
    "## Constraints & Preferences\n"
    "- [Any constraints, preferences, or requirements mentioned]\n"
    '- [Or "(none)" if none were mentioned]\n\n'
    "## Progress\n"
    "### Done\n"
    "- [x] [Completed tasks/changes]\n\n"
    "### In Progress\n"
    "- [ ] [Work that was started but not finished]\n\n"
    "### Blocked\n"
    "- [Issues preventing progress, if any]\n\n"
    "## Key Decisions\n"
    "- **[Decision]**: [Brief rationale]\n\n"
    "## Next Steps\n"
    "1. [What should happen next to continue this work]\n\n"
    "Keep each section concise. Preserve exact file paths, function names, "
    "and error messages."
)


@dataclass(frozen=True, slots=True)
class BranchPreparation:
    """The entries a tree leaves behind and the point both paths share."""

    entries: list[Entry]
    common_ancestor_id: str | None


def collect_branch_entries(
    current_path: list[Entry], target_path: list[Entry]
) -> BranchPreparation:
    """Entries on the current path that the target path does not share, oldest first."""
    current_ids = {entry.id for entry in current_path}
    target_ids = {entry.id for entry in target_path}
    common_ancestor_id = next(
        (entry.id for entry in reversed(target_path) if entry.id in current_ids),
        None,
    )
    return BranchPreparation(
        entries=[entry for entry in current_path if entry.id not in target_ids],
        common_ancestor_id=common_ancestor_id,
    )


async def summarize_branch(
    llm: StreamFn,
    preparation: BranchPreparation,
    *,
    tools: Sequence[Tool] = (),
    model: str | None = None,
    instructions: str | None = None,
    token_budget: int = 0,
) -> Summary:
    """Summarize the abandoned branch; no model call when it has no content."""
    messages = _branch_messages(preparation.entries, token_budget)
    if not messages:
        return Summary(text="No content to summarize")

    operations = collect_resources(
        [
            message
            for entry in preparation.entries
            if (message := entry_message(entry)) is not None
        ],
        tools,
    )
    prompt = BRANCH_SUMMARY_PROMPT
    if instructions:
        prompt = f"{prompt}\n\nAdditional focus: {instructions}"
    conversation = serialize_conversation(messages)
    request = f"<conversation>\n{conversation}\n</conversation>\n\n{prompt}"

    text = await complete_summary(
        llm, request, model=model, what="branch summarization"
    )
    text = BRANCH_SUMMARY_PREAMBLE + text

    read_files, modified_files = operations.lists()
    text += format_file_operations(read_files, modified_files)
    return Summary(
        text=text,
        read_files=tuple(read_files),
        modified_files=tuple(modified_files),
    )


def _branch_messages(entries: Sequence[Entry], token_budget: int) -> list[Message]:
    """Messages kept from newest to oldest until the budget is spent.

    Tool results are left out: what the tool did is already in the assistant's
    call, and a summary does not need the output. System messages are prompt
    state, not conversation, so they neither reach the summary nor spend the
    budget. Summaries stay even when they overflow the budget, because they are
    the only record of what came before.
    """
    kept: list[Message] = []
    total = 0
    for entry in reversed(entries):
        message = entry_message(entry)
        if message is None or isinstance(message, (ToolResultMessage, SystemMessage)):
            continue

        tokens = estimate_message_tokens(message)
        if token_budget > 0 and total + tokens > token_budget:
            if (
                isinstance(message, (BranchSummaryMessage, CompactionSummaryMessage))
                and total < token_budget * 0.9
            ):
                kept.insert(0, message)
                total += tokens
            break

        kept.insert(0, message)
        total += tokens
    return kept


__all__ = [
    "BRANCH_SUMMARY_PREAMBLE",
    "BRANCH_SUMMARY_PROMPT",
    "BranchPreparation",
    "collect_branch_entries",
    "summarize_branch",
]
