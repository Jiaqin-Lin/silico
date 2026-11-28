"""Find the cut point: which turns are summarized, and which stay whole.

The cut lands on a user message so the model never receives the second half of
a turn without its start. Newer turns are kept up to a token budget.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.core.messages import (
    CompactionSummaryMessage,
    Message,
    UserMessage,
    is_aborted,
)
from app.llm.estimate import estimate_message_tokens, estimate_messages_tokens
from app.store import Entry, project_entries


@dataclass(frozen=True, slots=True)
class Preparation:
    messages: list[Message]
    first_kept_entry_id: str
    previous_summary: str | None
    tokens_before: int
    previous_read_files: tuple[str, ...] = ()
    previous_modified_files: tuple[str, ...] = ()


def prepare(entries: list[Entry], *, keep_recent_tokens: int) -> Preparation | None:
    """Messages to summarize and the entry the kept tail starts at, or None."""
    projected = project_entries(entries)
    start = 0
    previous: CompactionSummaryMessage | None = None
    if projected and isinstance(projected[0].message, CompactionSummaryMessage):
        start = 1
        previous = projected[0].message

    first_kept = _first_kept(projected, start, keep_recent_tokens)
    if first_kept is None:
        return None

    messages = [
        entry.message
        for entry in projected[start:first_kept]
        if not is_aborted(entry.message)
    ]
    if not messages:
        return None

    return Preparation(
        messages=messages,
        first_kept_entry_id=projected[first_kept].id,
        previous_summary=None if previous is None else previous.summary,
        tokens_before=estimate_messages_tokens([entry.message for entry in projected]),
        previous_read_files=() if previous is None else tuple(previous.read_files),
        previous_modified_files=(
            () if previous is None else tuple(previous.modified_files)
        ),
    )


def _first_kept(
    entries: list[Entry], start: int, keep_recent_tokens: int
) -> int | None:
    candidates = [
        index
        for index in range(start, len(entries))
        if isinstance(entries[index].message, UserMessage)
    ]
    if not candidates:
        return None

    total = 0
    for index in range(len(entries) - 1, start - 1, -1):
        total += estimate_message_tokens(entries[index].message)
        if total >= keep_recent_tokens:
            kept = next((c for c in candidates if c >= index), candidates[-1])
            return kept if kept > start else None
    return candidates[0] if candidates[0] > start else None


__all__ = ["Preparation", "prepare"]
