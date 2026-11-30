"""Find the cut point: which turns are summarized, and which stay whole.

The cut lands on a user message so the model never receives the second half of
a turn without its start. Newer turns are kept up to a token budget. Entries
that carry no message (model changes, renames, edits) are stepped over, and
system messages are prompt state rather than conversation, so they are left out
of both the summary input and the token count.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.core.messages import (
    Message,
    SystemMessage,
    UserMessage,
    is_aborted,
)
from app.llm.estimate import conversation_tokens, estimate_message_tokens
from app.store import Entry, project_entries
from app.store.projection import entry_message
from app.store.session import CompactionEntry, MessageEntry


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
    previous: CompactionEntry | None = None
    if projected and isinstance(projected[0], CompactionEntry):
        start = 1
        previous = projected[0]

    first_kept = _first_kept(projected, start, keep_recent_tokens)
    if first_kept is None:
        return None

    messages = [
        entry.message
        for entry in projected[start:first_kept]
        if isinstance(entry, MessageEntry)
        and not isinstance(entry.message, SystemMessage)
        and not is_aborted(entry.message)
    ]
    if not messages:
        return None

    return Preparation(
        messages=messages,
        first_kept_entry_id=projected[first_kept].id,
        previous_summary=None if previous is None else previous.summary,
        tokens_before=_tokens(projected),
        previous_read_files=() if previous is None else tuple(previous.read_files),
        previous_modified_files=(
            () if previous is None else tuple(previous.modified_files)
        ),
    )


def _tokens(entries: list[Entry]) -> int:
    return conversation_tokens(
        [message for entry in entries if (message := entry_message(entry)) is not None]
    )


def _first_kept(
    entries: list[Entry], start: int, keep_recent_tokens: int
) -> int | None:
    candidates = [
        index
        for index in range(start, len(entries))
        if isinstance(entries[index], MessageEntry)
        and isinstance(entries[index].message, UserMessage)
    ]
    if not candidates:
        return None

    total = 0
    for index in range(len(entries) - 1, start - 1, -1):
        entry = entries[index]
        if isinstance(entry, MessageEntry) and not isinstance(
            entry.message, SystemMessage
        ):
            total += estimate_message_tokens(entry.message)
        if total >= keep_recent_tokens:
            kept = next((c for c in candidates if c >= index), candidates[-1])
            return kept if kept > start else None
    return candidates[0] if candidates[0] > start else None


__all__ = ["Preparation", "prepare"]
